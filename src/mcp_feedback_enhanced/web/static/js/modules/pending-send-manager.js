/**
 * MCP Feedback Enhanced - 待送出（撤回窗口）管理模組
 * =================================================
 *
 * 提交回饋後，伺服器先把它扣留在「撤回窗口」內：窗口內使用者可以撤回修改，
 * 到期（或點「立即送出」）才真正交給 AI。本模組負責窗口期間的頁面行為：
 * - 倒數條（剩餘秒數、撤回、立即送出）；
 * - 暫存剛提交的內容（文字、圖片），撤回時放回輸入區；
 * - 回饋真正送達之後才記進會話歷史（撤回掉的不應留下紀錄）；
 * - 重新整理或斷線重連後，依伺服器 status_update 的 pending_send 恢復倒數條。
 *
 * 倒數只是顯示：真正的到期由伺服器計時，並以通知告知頁面。
 *
 * 邏輯與 DOM 分開：邏輯只透過 options 傳入的 view、ui 等物件做事，
 * 所以可以在沒有瀏覽器的環境下單獨測試（見 tests/js）。
 */

(function() {
    'use strict';

    window.MCPFeedback = window.MCPFeedback || {};

    // 本地倒數歸零後多久仍沒收到伺服器通知，就主動問一次伺服器狀態（通知可能在斷線時丟失）
    const LATE_STATUS_CHECK_MS = 3000;
    // 倒數條刷新間隔
    const TICK_MS = 250;

    /**
     * 翻譯；i18n 還沒載入或缺翻譯時用傳入的繁中預設字串，並替換 {參數}
     */
    function translate(key, params, fallback) {
        if (window.i18nManager) {
            const text = window.i18nManager.t(key, params || {});
            if (text && text !== key) {
                return text;
            }
        }
        let result = fallback || key;
        Object.keys(params || {}).forEach(function(name) {
            result = result.split('{' + name + '}').join(params[name]);
        });
        return result;
    }

    /**
     * 待送出管理器建構函數
     *
     * @param {Object} options
     *   - send(message) -> boolean：送出 WebSocket 訊息
     *   - view：{ show, hide, setSeconds(n), setSending, setButtonsEnabled(bool) }
     *   - ui：{ setFeedbackState(state), getFeedbackState() }
     *   - constants：{ FEEDBACK_WAITING, FEEDBACK_PENDING_SEND }
     *   - restoreDraft({ feedback, images })：撤回時把內容放回輸入區
     *   - recordMessage(feedbackData)：送達後記進會話歷史
     *   - notify(text, type)：顯示提示
     *   - requestStatus()：向伺服器要一次狀態（兜底）
     *   - timers：{ now, setInterval, clearInterval, setTimeout, clearTimeout }，測試時替換
     */
    function PendingSendManager(options) {
        options = options || {};
        this.send = options.send;
        this.view = options.view;
        this.ui = options.ui;
        this.constants = options.constants;
        this.restoreDraft = options.restoreDraft;
        this.recordMessage = options.recordMessage;
        this.notify = options.notify;
        this.requestStatus = options.requestStatus;

        const timers = options.timers || {};
        this.now = timers.now || Date.now.bind(Date);
        this.setIntervalFn = timers.setInterval || window.setInterval.bind(window);
        this.clearIntervalFn = timers.clearInterval || window.clearInterval.bind(window);
        this.setTimeoutFn = timers.setTimeout || window.setTimeout.bind(window);
        this.clearTimeoutFn = timers.clearTimeout || window.clearTimeout.bind(window);

        // 剛提交、尚未確定送達或撤回的內容（feedbackData 原樣）
        this.draft = null;
        // 是否處在撤回窗口內
        this.active = false;
        this.deadline = 0;
        this.ticker = null;
        this.lateTimer = null;
    }

    /**
     * 暫存剛提交的內容：撤回時放回輸入區，送達時記進會話歷史
     */
    PendingSendManager.prototype.stashDraft = function(feedbackData) {
        this.draft = feedbackData;
    };

    /**
     * 丟棄暫存內容（例如傳送失敗）
     */
    PendingSendManager.prototype.discardDraft = function() {
        this.draft = null;
    };

    PendingSendManager.prototype.isActive = function() {
        return this.active;
    };

    /**
     * 進入（或以伺服器的剩餘秒數重新對時）撤回窗口
     *
     * @param {Object} info - 伺服器的 pending_send：{ window, remaining }（秒）
     */
    PendingSendManager.prototype.enter = function(info) {
        const remaining = Number(info && info.remaining);
        const remainingMs = remaining > 0 ? remaining * 1000 : 0;
        this.deadline = this.now() + remainingMs;
        this.active = true;

        if (this.ui.getFeedbackState() !== this.constants.FEEDBACK_PENDING_SEND) {
            this.ui.setFeedbackState(this.constants.FEEDBACK_PENDING_SEND);
        }
        this.view.show();
        this.view.setButtonsEnabled(true);
        // 重新對時：之前的計時與到期兜底都作廢
        this.stopTicker();
        this.clearLateTimer();
        this.render();
        // render 發現已經到期時不再需要計時器
        if (this.now() < this.deadline) {
            this.ticker = this.setIntervalFn(this.render.bind(this), TICK_MS);
        }
    };

    /**
     * 刷新倒數條；倒數歸零後停止計時，等待伺服器的送達通知
     */
    PendingSendManager.prototype.render = function() {
        const remainingMs = this.deadline - this.now();
        if (remainingMs > 0) {
            this.view.setSeconds(Math.ceil(remainingMs / 1000));
            return;
        }

        this.stopTicker();
        this.view.setSending();
        this.view.setButtonsEnabled(false);
        if (this.lateTimer === null) {
            const self = this;
            this.lateTimer = this.setTimeoutFn(function() {
                self.lateTimer = null;
                if (self.active) {
                    self.requestStatus();
                }
            }, LATE_STATUS_CHECK_MS);
        }
    };

    PendingSendManager.prototype.stopTicker = function() {
        if (this.ticker !== null) {
            this.clearIntervalFn(this.ticker);
            this.ticker = null;
        }
    };

    /**
     * 離開撤回窗口：停止計時、收起倒數條
     */
    PendingSendManager.prototype.exit = function() {
        this.active = false;
        this.stopTicker();
        this.clearLateTimer();
        this.view.hide();
        this.view.setButtonsEnabled(true);
    };

    PendingSendManager.prototype.clearLateTimer = function() {
        if (this.lateTimer !== null) {
            this.clearTimeoutFn(this.lateTimer);
            this.lateTimer = null;
        }
    };

    /**
     * 使用者點「撤回」：只發請求，結果以伺服器通知為準
     */
    PendingSendManager.prototype.retract = function() {
        if (!this.active) {
            return;
        }
        this.sendRequest({ type: 'retract_feedback' });
    };

    /**
     * 使用者點「立即送出」
     */
    PendingSendManager.prototype.flush = function() {
        if (!this.active) {
            return;
        }
        this.sendRequest({ type: 'flush_feedback' });
    };

    PendingSendManager.prototype.sendRequest = function(message) {
        // 請求發出後到伺服器回應前不再接受第二次點擊；發送失敗時恢復按鈕讓使用者重試
        this.view.setButtonsEnabled(false);
        if (!this.send(message)) {
            this.view.setButtonsEnabled(true);
            this.notify(translate('feedback.sendFailed', null, '傳送失敗，請重試'), 'error');
        }
    };

    /**
     * 回饋已送達 AI（到期、立即送出，或斷線期間送達後重連得知）
     */
    PendingSendManager.prototype.onDelivered = function() {
        this.exit();
        const draft = this.draft;
        this.draft = null;
        // 撤回掉的內容不留紀錄：到這裡才記進會話歷史
        if (draft) {
            this.recordMessage(draft);
        }
    };

    /**
     * 撤回成功：把內容放回輸入區，回到等待狀態讓使用者修改後重新提交
     *
     * @param {Object} data - 伺服器通知；feedback 是被撤回的原文
     */
    PendingSendManager.prototype.onRetracted = function(data) {
        this.exit();
        const draft = this.draft;
        this.draft = null;

        const serverText = data && typeof data.feedback === 'string' ? data.feedback : null;
        const feedback = serverText !== null ? serverText : (draft ? draft.feedback : '');
        const serverImages = data && Array.isArray(data.images) ? data.images : null;
        const images = serverImages || (draft && Array.isArray(draft.images) ? draft.images : []);

        this.ui.setFeedbackState(this.constants.FEEDBACK_WAITING);
        this.restoreDraft({ feedback: feedback, images: images });

        // 沒有本地暫存表示窗口期間重新整理過：文字能找回，圖片需要重新添加
        this.notify(
            draft || serverImages ?
                translate('pendingSend.retracted', null, '已撤回，內容已放回輸入框，可以修改後重新提交') :
                translate('pendingSend.retractedReload', null, '已撤回，文字已放回輸入框；圖片需要重新添加'),
            'success'
        );
    };

    /**
     * 伺服器說已經沒有待送出回饋：點撤回或立即送出時窗口剛好結束
     */
    PendingSendManager.prototype.onNotPending = function() {
        this.notify(translate('pendingSend.tooLate', null, '回饋已經送出，無法撤回'), 'warning');
        // 窗口已不存在：送達通知若已在路上會很快到；保險起見問一次伺服器
        this.requestStatus();
    };

    /**
     * 依伺服器的 status_update 校正本地狀態（重新整理、斷線重連、通知丟失時都靠它）
     *
     * @returns {boolean} 伺服器是否仍在扣留回饋；true 時呼叫端不該把它當作一般的「等待回饋」
     */
    PendingSendManager.prototype.syncFromStatus = function(statusInfo) {
        const info = statusInfo && statusInfo.pending_send;
        if (info && typeof info === 'object') {
            this.enter(info);
            return true;
        }

        const submitted = statusInfo && statusInfo.status === 'feedback_submitted';
        if (this.active) {
            // 伺服器已經沒有待送出回饋，但送達或撤回的通知沒有收到
            if (submitted) {
                this.onDelivered();
            } else {
                this.exit();
                this.ui.setFeedbackState(this.constants.FEEDBACK_WAITING);
                const draft = this.draft;
                this.draft = null;
                if (draft) {
                    this.restoreDraft({ feedback: draft.feedback, images: draft.images || [] });
                }
            }
        } else if (submitted && this.draft) {
            // 窗口在斷線期間到期送達：重連後補記歷史
            this.onDelivered();
        }
        return false;
    };

    /**
     * 新會話開始：窗口與暫存內容都作廢
     */
    PendingSendManager.prototype.reset = function() {
        this.exit();
        this.draft = null;
    };

    /**
     * 建立操作頁面 DOM 的視圖；頁面沒有待送出條（舊模板）時回傳 null
     */
    function createDomView(doc) {
        doc = doc || document;
        const bar = doc.getElementById('pendingSendBar');
        const text = doc.getElementById('pendingSendText');
        const retractBtn = doc.getElementById('pendingSendRetractBtn');
        const flushBtn = doc.getElementById('pendingSendFlushBtn');
        if (!bar || !text || !retractBtn || !flushBtn) {
            return null;
        }

        return {
            show: function() {
                bar.style.display = '';
            },
            hide: function() {
                bar.style.display = 'none';
            },
            setSeconds: function(seconds) {
                text.textContent = translate('pendingSend.countdown', { seconds: seconds }, '回饋將在 {seconds} 秒後送出');
            },
            setSending: function() {
                text.textContent = translate('pendingSend.sending', null, '正在送出...');
            },
            setButtonsEnabled: function(enabled) {
                retractBtn.disabled = !enabled;
                flushBtn.disabled = !enabled;
            },
            bind: function(onRetract, onFlush) {
                retractBtn.addEventListener('click', onRetract);
                flushBtn.addEventListener('click', onFlush);
            }
        };
    }

    window.MCPFeedback.PendingSendManager = PendingSendManager;
    window.MCPFeedback.createPendingSendView = createDomView;

    console.log('✅ PendingSendManager 模組載入完成');

})();
