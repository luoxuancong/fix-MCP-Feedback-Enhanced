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

    // 伺服器拒絕糾正的原因 -> [翻譯 key, 繁中預設]
    const REJECT_MESSAGES = {
        empty: ['interrupt.empty', '請輸入要發送的糾正內容'],
        too_long: ['interrupt.tooLong', '糾正內容太長，請精簡後再發送'],
        too_many: ['interrupt.tooMany', '還有太多糾正尚未送達，請稍後再發'],
        not_submitted: ['interrupt.notSubmitted', '目前還不能發送糾正，請等回饋送出後再試']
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
    function translate(key, fallback) {
        if (window.i18nManager) {
            const text = window.i18nManager.t(key, {});
            if (text && text !== key) {
                return text;
            }
        }
        return fallback || key;
    }

    function translatePair(pair) {
        return translate(pair[0], pair[1]);
    }

    /**
     * 糾正管理器建構函數
     *
     * @param {Object} options
     *   - send(message) -> boolean：送出 WebSocket 訊息
     *   - view：{ showPanel, hidePanel, setHint(text), renderItems(items, onRevoke), setBusy(bool) }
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
    }

    /**
     * 依伺服器的 status_update 校正：是否處於可發送糾正的階段、糾正列表、hook 狀態
     */
    InterruptManager.prototype.syncFromStatus = function(statusInfo) {
        const capabilities = (statusInfo && statusInfo.capabilities) || {};
        const working = capabilities.interrupt === true && statusInfo.status === 'feedback_submitted';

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
            return {
                id: item.id,
                text: item.text,
                status: item.status,
                label: translatePair(STATUS_LABELS[item.status] || STATUS_LABELS.missing)
            };
        }), this.revoke.bind(this));
        this.view.showPanel();
    };

    /**
     * 發送糾正：文字來自糾正輸入框，伺服器回執後才清空；等回執期間發送按鈕停用
     */
    InterruptManager.prototype.submit = function() {
        const text = (this.getText() || '').trim();
        if (!text) {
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

        if (!this.send({ type: 'submit_interrupt', text: text })) {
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
                // 已被伺服器接收，輸入框可以清空了
                this.clearText();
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
        const hadText = !!(this.getText() || '').trim();
        this.clearText();
        if (hadText) {
            this.notify(translate('interrupt.draftDiscarded', '本輪已結束，未發送的糾正已清除'), 'info');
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
            }
        };
    }

    window.MCPFeedback.InterruptManager = InterruptManager;
    window.MCPFeedback.createInterruptView = createDomView;

    console.log('✅ InterruptManager 模組載入完成');

})();
