/**
 * MCP Feedback Enhanced - AI 工作期間糾正管理模組
 * =============================================
 *
 * 回饋送達後 AI 還在工作，使用者發現它走偏了：在糾正面板自己的輸入框發送「糾正」，
 * 回饋輸入框維持禁用，不與糾正混用。
 * 糾正由伺服器放進收件箱，Cursor 的 hook 在 AI 下一次工具調用之前把它交給 AI；
 * 沒有安裝 hook（或 AI 一直沒有再調用工具）時，AI 下一次調用 interactive_feedback
 * 會隨調用結果補發，不會丟失。
 *
 * 本模組負責頁面這一側：
 * - 糾正面板：提示、已發送的糾正列表（待送達 / AI 已收到 / 已補發 / 已撤銷 / 已過期）、糾正輸入框；
 * - 發送糾正、撤銷還沒送達的糾正；
 * - 糾正可以附帶圖片（選擇檔案、在輸入框貼上），伺服器告知支援
 *   （capabilities.interrupt_images）時才啟用；
 * - 有待送達的糾正時輕量輪詢送達狀態。
 *
 * 糾正的文字一律用 textContent 渲染，不經 innerHTML。
 * 邏輯與 DOM 分開，邏輯只透過 options 傳入的 view 等物件做事，可以單獨測試（見 tests/js）。
 */

(function() {
    'use strict';

    window.MCPFeedback = window.MCPFeedback || {};

    // 有待送達的糾正時，多久向伺服器問一次送達狀態
    const POLL_INTERVAL_MS = 2000;
    // 發送糾正後等回執的最長時間；超過就允許再次發送（回執可能在斷線時丟失）
    const SUBMIT_TIMEOUT_MS = 8000;

    // 糾正附帶圖片的上限，與 web/utils/interrupt_inbox.py 的 INTERRUPT_MAX_IMAGES /
    // INTERRUPT_MAX_IMAGE_BYTES / INTERRUPT_MAX_TOTAL_IMAGE_BYTES 一致（改動要同步）。
    // 總量必須遠小於 WebSocket 單幀上限（16MB，base64 會膨脹三分之一），超過連線會被關閉
    const MAX_IMAGES = 5;
    const MAX_IMAGE_BYTES = 5 * 1024 * 1024;
    const MAX_TOTAL_IMAGE_BYTES = 8 * 1024 * 1024;
    // 與伺服器按檔案頭識別的類型一致
    const IMAGE_TYPES = ['image/png', 'image/jpeg', 'image/gif', 'image/webp'];

    // 伺服器拒絕糾正的原因 -> [翻譯 key, 繁中預設]
    const REJECT_MESSAGES = {
        empty: ['interrupt.empty', '請輸入要發送的糾正內容'],
        too_long: ['interrupt.tooLong', '糾正內容太長，請精簡後再發送'],
        too_many: ['interrupt.tooMany', '還有太多糾正尚未送達，請稍後再發'],
        not_submitted: ['interrupt.notSubmitted', '目前還不能發送糾正，請等回饋送出後再試'],
        bad_image: ['interrupt.badImage', '圖片無法使用，請換一張（支援 PNG、JPEG、GIF、WebP）'],
        too_many_images: ['interrupt.tooManyImages', '圖片張數超過上限，請減少後再發送'],
        image_too_large: ['interrupt.imageTooLarge', '圖片太大，請縮小或減少後再發送']
    };

    // 糾正狀態 -> [翻譯 key, 繁中預設]
    const STATUS_LABELS = {
        pending: ['interrupt.status.pending', '待送達'],
        consumed: ['interrupt.status.consumed', 'AI 已收到'],
        fallback: ['interrupt.status.fallback', '已隨本次呼叫補發給 AI'],
        revoked: ['interrupt.status.revoked', '已撤銷'],
        expired: ['interrupt.status.expired', '已過期，未送達'],
        missing: ['interrupt.status.missing', '狀態未知']
    };

    /**
     * 翻譯；i18n 還沒載入或缺翻譯時用傳入的繁中預設字串
     */
    function translate(key, fallback, params) {
        if (window.i18nManager) {
            const text = window.i18nManager.t(key, params || {});
            if (text && text !== key) {
                return text;
            }
        }
        return fill(fallback || key, params);
    }

    /**
     * 把 {name} 佔位符換成實際值；走 i18n 時它自己會填，用預設字串時這裡填
     */
    function fill(text, params) {
        let result = text;
        Object.keys(params || {}).forEach(function(name) {
            result = result.split('{' + name + '}').join(params[name]);
        });
        return result;
    }

    /**
     * 位元組數轉成「512 KB」「5 MB」這樣的顯示
     */
    function formatSize(bytes) {
        const mb = bytes / (1024 * 1024);
        return mb >= 1 ?
            mb.toFixed(mb % 1 === 0 ? 0 : 1) + ' MB' :
            Math.round(bytes / 1024) + ' KB';
    }

    /**
     * 讀成 base64（不含 data URL 前綴），與回饋的圖片同格式
     */
    function readFileAsBase64(file) {
        return new Promise(function(resolve, reject) {
            const reader = new FileReader();
            reader.onload = function() {
                resolve(String(reader.result).split(',')[1] || '');
            };
            reader.onerror = reject;
            reader.readAsDataURL(file);
        });
    }

    function translatePair(pair) {
        return translate(pair[0], pair[1]);
    }

    /**
     * 糾正管理器建構函數
     *
     * @param {Object} options
     *   - send(message) -> boolean：送出 WebSocket 訊息
     *   - view：{ showPanel, hidePanel, setHint(text), renderItems(items, onRevoke), setBusy(bool),
     *            setImagesEnabled(bool), renderImages(images, onRemove) }
     *   - getImageLimit() -> number：頁面「圖片大小限制」設定（位元組，0 表示不另外限制）
     *   - readFile(file) -> Promise<base64>：讀取圖片檔案，測試時替換
     *   - getText() -> string / clearText()：讀取、清空糾正輸入框
     *   - notify(text, type)：顯示提示
     *   - requestStatus()：向伺服器要一次狀態（兜底）
     *   - timers：{ setInterval, clearInterval, setTimeout, clearTimeout }，測試時替換
     */
    function InterruptManager(options) {
        options = options || {};
        this.send = options.send;
        this.view = options.view;
        this.getText = options.getText;
        this.clearText = options.clearText;
        this.notify = options.notify;
        this.requestStatus = options.requestStatus;
        this.getImageLimit = options.getImageLimit || function() { return 0; };
        this.readFile = options.readFile || readFileAsBase64;

        const timers = options.timers || {};
        this.setIntervalFn = timers.setInterval || window.setInterval.bind(window);
        this.clearIntervalFn = timers.clearInterval || window.clearInterval.bind(window);
        this.setTimeoutFn = timers.setTimeout || window.setTimeout.bind(window);
        this.clearTimeoutFn = timers.clearTimeout || window.clearTimeout.bind(window);

        // 是否處於「AI 工作中、可發送糾正」
        this.working = false;
        this.items = [];
        // true / false / null（未知）：插話 hook 是否已安裝
        this.hookInstalled = null;
        this.submitting = false;
        this.submitTimer = null;
        this.pollTimer = null;
        // 糾正附帶的圖片：{ name, size, type, data(base64) }；伺服器告知支援才啟用
        this.images = [];
        this.imagesSupported = false;
        // 正在讀取、還沒進入 this.images 的圖片：讀取是非同步的，連續兩次添加時，
        // 第二次要把第一次占的額度算進去，否則合起來會超過張數與總量上限
        this.readingCount = 0;
        this.readingBytes = 0;
    }

    /**
     * 依伺服器的 status_update 校正：是否處於可發送糾正的階段、糾正列表、hook 狀態
     */
    InterruptManager.prototype.syncFromStatus = function(statusInfo) {
        const capabilities = (statusInfo && statusInfo.capabilities) || {};
        const working = capabilities.interrupt === true && statusInfo.status === 'feedback_submitted';

        // 舊版伺服器沒有這個能力：圖片入口隱藏，免得圖片被伺服器靜默丟掉
        this.imagesSupported = capabilities.interrupt_images === true;
        if (!this.imagesSupported && this.images.length > 0) {
            // 同一個頁面連到了不支援附圖的伺服器（例如換回舊版）：已添加的圖片發出去會被
            // 靜默丟掉，而且縮圖會隨入口一起消失，使用者看不見卻還帶著它們，所以一併清掉
            this.clearImages();
            this.notify(translate('interrupt.imageUnsupported', '目前的伺服器版本不支援糾正附圖，請重啟 MCP 服務後再試'), 'warning');
        }
        this.items = Array.isArray(statusInfo.interrupts) ? statusInfo.interrupts : [];
        this.hookInstalled = typeof statusInfo.interrupt_hook_installed === 'boolean' ?
            statusInfo.interrupt_hook_installed : null;
        this.setWorking(working);
        this.render();
    };

    /**
     * 進入或離開「AI 工作中」階段
     */
    InterruptManager.prototype.setWorking = function(working) {
        if (this.working !== working) {
            this.working = working;
            if (!working) {
                this.finishSubmit();
                this.discardDraft();
            }
        }
        this.updatePolling();
    };

    /**
     * 回饋剛送達 AI：進入「AI 工作中」階段
     *
     * 送達通知不帶 status_update，所以不能等 syncFromStatus。
     * 呼叫方須先確認伺服器支援糾正（capabilities.interrupt）。
     */
    InterruptManager.prototype.onFeedbackDelivered = function() {
        this.setWorking(true);
        this.render();
    };

    /**
     * 渲染提示與糾正列表；面板只在 AI 工作中顯示
     */
    InterruptManager.prototype.render = function() {
        if (!this.working) {
            this.view.hidePanel();
            return;
        }
        this.view.setHint(this.hookInstalled === false ?
            translate('interrupt.hintNoHook', '尚未安裝插話 hook：糾正會在 AI 下一次呼叫 interactive_feedback 時才送達。') :
            translate('interrupt.hintHook', '糾正會在 AI 下一次執行工具（讀寫檔案、執行命令等）之前送達；無法打斷它正在生成的內容或正在執行的長時間命令。'));
        this.view.renderItems(this.items.map(function(item) {
            const imageCount = Number(item.image_count) || 0;
            return {
                id: item.id,
                // 只發了圖片時沒有文字，顯示一句說明，免得列表裡是一行空白
                text: item.text || (imageCount > 0 ? translate('interrupt.imageOnly', '（只發送了圖片）') : ''),
                status: item.status,
                label: translatePair(STATUS_LABELS[item.status] || STATUS_LABELS.missing),
                imageLabel: imageCount > 0 ?
                    translate('interrupt.imageCount', '含 {count} 張圖片', { count: imageCount }) : ''
            };
        }), this.revoke.bind(this));
        this.view.setImagesEnabled(this.imagesSupported);
        this.view.showPanel();
    };

    /**
     * 發送糾正：文字來自糾正輸入框、圖片來自已添加的圖片，文字與圖片至少要有一樣；
     * 伺服器回執後才清空；等回執期間發送按鈕停用
     */
    InterruptManager.prototype.submit = function() {
        const text = (this.getText() || '').trim();
        const hasImages = this.images.length > 0;
        if (!text && !hasImages) {
            this.notify(translatePair(REJECT_MESSAGES.empty), 'warning');
            return;
        }
        if (this.submitting) {
            return;
        }

        this.submitting = true;
        this.view.setBusy(true);
        const self = this;
        this.submitTimer = this.setTimeoutFn(function() {
            self.submitTimer = null;
            self.finishSubmit();
        }, SUBMIT_TIMEOUT_MS);

        const message = { type: 'submit_interrupt', text: text };
        if (hasImages) {
            message.images = this.images.map(function(image) {
                return { name: image.name, size: image.size, type: image.type, data: image.data };
            });
        }
        if (!this.send(message)) {
            this.finishSubmit();
            this.notify(translate('feedback.sendFailed', '傳送失敗，請重試'), 'error');
        }
    };

    /**
     * 撤銷一條還沒送達的糾正；結果以伺服器的 interrupt_update 為準
     */
    InterruptManager.prototype.revoke = function(id) {
        if (!this.send({ type: 'revoke_interrupt', id: id })) {
            this.notify(translate('feedback.sendFailed', '傳送失敗，請重試'), 'error');
        }
    };

    /**
     * 處理伺服器的 interrupt_posted / interrupt_rejected / interrupt_update
     */
    InterruptManager.prototype.handleMessage = function(data) {
        switch (data.type) {
            case 'interrupt_posted':
                this.finishSubmit();
                this.applyItems(data.interrupts, data.item);
                if (typeof data.interrupt_hook_installed === 'boolean') {
                    this.hookInstalled = data.interrupt_hook_installed;
                }
                // 已被伺服器接收，輸入框與圖片可以清空了
                this.clearText();
                this.clearImages();
                this.notify(translate('interrupt.posted', '糾正已記下，等待送達 AI'), 'success');
                break;

            case 'interrupt_rejected':
                // 被拒絕時保留輸入框內容，讓使用者修改後再發
                this.finishSubmit();
                this.notify(
                    translatePair(REJECT_MESSAGES[data.reason] || REJECT_MESSAGES.not_submitted),
                    'warning'
                );
                if (data.reason === 'not_submitted') {
                    // 頁面以為在工作中、伺服器卻不認：校正一次狀態
                    this.requestStatus();
                }
                break;

            case 'interrupt_update':
                this.applyItems(data.interrupts);
                this.notifyRevokeResult(data.revoke_result);
                break;

            default:
                return;
        }
        this.render();
        this.updatePolling();
    };

    InterruptManager.prototype.applyItems = function(items, fallbackItem) {
        if (Array.isArray(items)) {
            this.items = items;
        } else if (fallbackItem) {
            this.items = this.items.concat([fallbackItem]);
        }
    };

    InterruptManager.prototype.notifyRevokeResult = function(result) {
        if (result === 'revoked') {
            this.notify(translate('interrupt.revoked', '糾正已撤銷'), 'success');
        } else if (result === 'consumed' || result === 'fallback') {
            this.notify(translate('interrupt.revokeTooLate', '來不及撤銷：AI 已經收到這條糾正'), 'warning');
        } else if (result === 'expired' || result === 'missing') {
            this.notify(translate('interrupt.revokeGone', '這條糾正已不在待送達列表中'), 'warning');
        }
        // pending：對方正好在處理，繼續輪詢即可看到最終狀態，不提示
    };

    InterruptManager.prototype.finishSubmit = function() {
        this.submitting = false;
        this.clearSubmitTimer();
        this.view.setBusy(false);
    };

    /**
     * 離開「AI 工作中」時，輸入框裡還沒發送的糾正已經沒有對象可以糾正：
     * 清掉並提示，免得下一輪冒出上一輪的舊內容
     */
    InterruptManager.prototype.discardDraft = function() {
        const hadDraft = !!(this.getText() || '').trim() || this.images.length > 0;
        this.clearText();
        this.clearImages();
        if (hadDraft) {
            this.notify(translate('interrupt.draftDiscarded', '本輪已結束，未發送的糾正已清除'), 'info');
        }
    };

    /**
     * 添加圖片（選擇檔案、貼上都走這裡）：逐張檢查類型、大小、張數與總量，
     * 通過的讀成 base64；不合格的只提示並略過，不影響其他圖片
     */
    InterruptManager.prototype.addFiles = function(files) {
        if (!this.working) {
            return Promise.resolve();
        }
        if (!this.imagesSupported) {
            this.notify(translate('interrupt.imageUnsupported', '目前的伺服器版本不支援糾正附圖，請重啟 MCP 服務後再試'), 'warning');
            return Promise.resolve();
        }

        // 單張上限：頁面的「圖片大小限制」設定與糾正自己的上限取小者（設定為 0 表示不另外限制）
        const userLimit = Number(this.getImageLimit()) || 0;
        const maxBytes = userLimit > 0 ? Math.min(userLimit, MAX_IMAGE_BYTES) : MAX_IMAGE_BYTES;
        const accepted = [];
        let acceptedBytes = 0;
        let total = this.totalImageBytes() + this.readingBytes;
        const list = Array.prototype.slice.call(files || []);

        for (let i = 0; i < list.length; i++) {
            const file = list[i];
            if (IMAGE_TYPES.indexOf(file.type) === -1) {
                this.notify(translate('interrupt.imageTypeUnsupported',
                    '只支援 PNG、JPEG、GIF、WebP 圖片：{filename}', { filename: file.name }), 'warning');
                continue;
            }
            if (this.images.length + this.readingCount + accepted.length >= MAX_IMAGES) {
                this.notify(translate('interrupt.imageLimit', '最多附帶 {max} 張圖片', { max: MAX_IMAGES }), 'warning');
                break;
            }
            if (file.size > maxBytes) {
                this.notify(translate('fileUpload.fileSizeExceeded',
                    '圖片大小超過限制 ({limit}): {filename}',
                    { limit: formatSize(maxBytes), filename: file.name }), 'warning');
                continue;
            }
            if (total + file.size > MAX_TOTAL_IMAGE_BYTES) {
                this.notify(translate('interrupt.imageTotalTooLarge',
                    '圖片總大小超過上限（{limit}）', { limit: formatSize(MAX_TOTAL_IMAGE_BYTES) }), 'warning');
                break;
            }
            total += file.size;
            acceptedBytes += file.size;
            accepted.push(file);
        }
        if (!accepted.length) {
            return Promise.resolve();
        }

        // 讀取期間先占住額度；讀完或失敗都要還回去（released 保證只還一次）
        this.readingCount += accepted.length;
        this.readingBytes += acceptedBytes;
        const self = this;
        let released = false;
        const release = function() {
            if (!released) {
                released = true;
                self.readingCount -= accepted.length;
                self.readingBytes -= acceptedBytes;
            }
        };
        return Promise.all(accepted.map(function(file) {
            return self.readFile(file).then(function(data) {
                return { name: file.name || 'image', size: file.size, type: file.type, data: data };
            });
        })).then(function(loaded) {
            release();
            // 讀取期間已經離開工作階段（AI 又調用了 interactive_feedback）：糾正沒有對象了
            if (!self.working) {
                return;
            }
            loaded.forEach(function(image) {
                if (self.images.length < MAX_IMAGES) {
                    self.images.push(image);
                }
            });
            self.renderImages();
        }).catch(function() {
            release();
            self.notify(translate('fileUpload.processingFailed', '檔案處理失敗，請重試'), 'error');
        });
    };

    InterruptManager.prototype.totalImageBytes = function() {
        return this.images.reduce(function(sum, image) {
            return sum + image.size;
        }, 0);
    };

    /**
     * 重畫縮圖；只在圖片有變動時呼叫，不放進 render()：
     * 送達狀態輪詢每 2 秒會重畫一次列表，縮圖不該跟著閃
     */
    InterruptManager.prototype.renderImages = function() {
        this.view.renderImages(this.images, this.removeImage.bind(this));
    };

    InterruptManager.prototype.removeImage = function(index) {
        if (index >= 0 && index < this.images.length) {
            this.images.splice(index, 1);
            this.renderImages();
        }
    };

    InterruptManager.prototype.clearImages = function() {
        if (this.images.length > 0) {
            this.images = [];
            this.renderImages();
        }
    };

    InterruptManager.prototype.clearSubmitTimer = function() {
        if (this.submitTimer !== null) {
            this.clearTimeoutFn(this.submitTimer);
            this.submitTimer = null;
        }
    };

    /**
     * 有待送達的糾正時定期問伺服器送達狀態，沒有就停止
     */
    InterruptManager.prototype.updatePolling = function() {
        const needPolling = this.working && this.items.some(function(item) {
            return item.status === 'pending';
        });

        if (needPolling && this.pollTimer === null) {
            const self = this;
            this.pollTimer = this.setIntervalFn(function() {
                self.send({ type: 'interrupt_status' });
            }, POLL_INTERVAL_MS);
        } else if (!needPolling && this.pollTimer !== null) {
            this.clearIntervalFn(this.pollTimer);
            this.pollTimer = null;
        }
    };

    /**
     * 新會話開始：糾正列表、輪詢與輸入狀態都作廢
     */
    InterruptManager.prototype.reset = function() {
        this.items = [];
        this.hookInstalled = null;
        this.finishSubmit();
        this.setWorking(false);
        this.render();
    };

    /**
     * 建立操作頁面 DOM 的視圖；頁面沒有糾正面板（舊模板）時回傳 null
     */
    function createDomView(doc) {
        doc = doc || document;
        const panel = doc.getElementById('interruptPanel');
        const hint = doc.getElementById('interruptHint');
        const list = doc.getElementById('interruptList');
        const input = doc.getElementById('interruptInput');
        const sendBtn = doc.getElementById('interruptSendBtn');
        if (!panel || !hint || !list || !input || !sendBtn) {
            return null;
        }
        // 圖片相關元素是後加的，舊模板沒有：缺了只是不提供附圖，不影響糾正本身
        const imageBtn = doc.getElementById('interruptImageBtn');
        const imageInput = doc.getElementById('interruptImageInput');
        const imageList = doc.getElementById('interruptImages');
        const hasImageUi = !!(imageBtn && imageInput && imageList);

        return {
            showPanel: function() {
                panel.style.display = '';
            },
            hidePanel: function() {
                panel.style.display = 'none';
            },
            setHint: function(text) {
                hint.textContent = text;
            },
            renderItems: function(items, onRevoke) {
                list.textContent = '';
                items.forEach(function(item) {
                    const row = doc.createElement('li');
                    row.className = 'interrupt-item';
                    row.setAttribute('data-status', item.status);

                    const text = doc.createElement('span');
                    text.className = 'interrupt-item-text';
                    text.textContent = item.text;
                    row.appendChild(text);

                    if (item.imageLabel) {
                        const images = doc.createElement('span');
                        images.className = 'interrupt-item-images';
                        images.textContent = item.imageLabel;
                        row.appendChild(images);
                    }

                    const badge = doc.createElement('span');
                    badge.className = 'interrupt-badge';
                    badge.textContent = item.label;
                    row.appendChild(badge);

                    if (item.status === 'pending') {
                        const revokeBtn = doc.createElement('button');
                        revokeBtn.type = 'button';
                        revokeBtn.className = 'interrupt-revoke-btn';
                        revokeBtn.textContent = translate('interrupt.revoke', '撤銷');
                        revokeBtn.addEventListener('click', function() {
                            revokeBtn.disabled = true;
                            onRevoke(item.id);
                        });
                        row.appendChild(revokeBtn);
                    }
                    list.appendChild(row);
                });
            },
            /**
             * 等伺服器回執期間停用發送按鈕，防止連點重複發送
             */
            setBusy: function(busy) {
                sendBtn.disabled = busy;
            },
            /**
             * 是否提供附圖入口；關閉時一併清掉縮圖
             */
            setImagesEnabled: function(enabled) {
                if (!hasImageUi) {
                    return;
                }
                imageBtn.style.display = enabled ? '' : 'none';
                if (!enabled) {
                    imageList.textContent = '';
                }
            },
            /**
             * 渲染待發送的圖片縮圖；檔名只放進 title / alt 屬性，圖片資料是 FileReader
             * 讀出的 base64，類型經過白名單檢查，都不會被當成 HTML 解析
             */
            renderImages: function(images, onRemove) {
                if (!hasImageUi) {
                    return;
                }
                imageList.textContent = '';
                images.forEach(function(image, index) {
                    const cell = doc.createElement('div');
                    cell.className = 'interrupt-image';

                    const thumb = doc.createElement('img');
                    thumb.src = 'data:' + image.type + ';base64,' + image.data;
                    thumb.title = image.name;
                    thumb.alt = image.name;
                    cell.appendChild(thumb);

                    const removeBtn = doc.createElement('button');
                    removeBtn.type = 'button';
                    removeBtn.className = 'interrupt-image-remove';
                    removeBtn.textContent = translate('interrupt.imageRemove', '移除');
                    removeBtn.addEventListener('click', function() {
                        onRemove(index);
                    });
                    cell.appendChild(removeBtn);

                    imageList.appendChild(cell);
                });
            },
            /**
             * 綁定發送：點發送按鈕，或在糾正輸入框按 Ctrl/Cmd+Enter
             */
            bind: function(onSubmit) {
                sendBtn.addEventListener('click', function() {
                    onSubmit();
                });
                input.addEventListener('keydown', function(event) {
                    if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
                        event.preventDefault();
                        // 頁面全域的 Ctrl+Enter 是提交回饋，這裡的按鍵只屬於糾正
                        event.stopPropagation();
                        onSubmit();
                    }
                });
            },
            /**
             * 綁定附圖：點「添加圖片」選檔，或在糾正輸入框貼上圖片
             */
            bindImages: function(onFiles) {
                if (!hasImageUi) {
                    return;
                }
                imageBtn.addEventListener('click', function() {
                    imageInput.click();
                });
                imageInput.addEventListener('change', function() {
                    const files = Array.prototype.slice.call(imageInput.files || []);
                    // 清掉選擇，下次再選同一張圖片也能觸發 change
                    imageInput.value = '';
                    if (files.length > 0) {
                        onFiles(files);
                    }
                });
                input.addEventListener('paste', function(event) {
                    const items = (event.clipboardData && event.clipboardData.items) || [];
                    const files = [];
                    for (let i = 0; i < items.length; i++) {
                        if (items[i].kind === 'file' && String(items[i].type).indexOf('image/') === 0) {
                            const file = items[i].getAsFile();
                            if (file) {
                                files.push(file);
                            }
                        }
                    }
                    if (files.length > 0) {
                        // 頁面全域的貼上處理會把圖片加進回饋區：糾正輸入框裡的圖片歸這裡，
                        // 不讓事件冒泡到 document
                        event.preventDefault();
                        event.stopPropagation();
                        onFiles(files);
                    }
                });
            }
        };
    }

    window.MCPFeedback.InterruptManager = InterruptManager;
    window.MCPFeedback.createInterruptView = createDomView;

    console.log('✅ InterruptManager 模組載入完成');

})();
