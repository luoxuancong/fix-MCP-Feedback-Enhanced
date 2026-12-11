/**
 * 前端「撤回窗口」与「AI 工作期間糾正」管理模組的邏輯測試
 *
 * 直接載入真正的模組檔案，在沒有瀏覽器的環境下執行：計時器、DOM 都換成假的，
 * 所以能驗證倒數、撤回恢復、重新整理後恢復、輪詢、渲染安全等邏輯，
 * 並且能發現「模組載入就拋錯」這類語法檢查看不出來的問題。
 * 另外也載入 app.js，覆蓋自動提交倒數（autoSubmitManager）的啟動與重置規則。
 *
 * 執行：node --test tests/js
 */

'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const MODULES = path.resolve(
    __dirname,
    '../../src/mcp_feedback_enhanced/web/static/js/modules'
);

const TRANSLATIONS = {
    'pendingSend.countdown': '回饋將在 {seconds} 秒後送出',
    'pendingSend.sending': '正在送出...',
    'pendingSend.retracted': 'RETRACTED',
    'pendingSend.retractedReload': 'RETRACTED_RELOAD',
    'pendingSend.tooLate': 'TOO_LATE',
    'feedback.sendFailed': 'SEND_FAILED',
    'interrupt.posted': 'POSTED',
    'interrupt.revoked': 'REVOKED',
    'interrupt.revokeTooLate': 'REVOKE_TOO_LATE',
    'interrupt.revokeGone': 'REVOKE_GONE',
    'interrupt.empty': 'EMPTY',
    'interrupt.notSubmitted': 'NOT_SUBMITTED',
    'interrupt.hintHook': 'HINT_HOOK',
    'interrupt.hintNoHook': 'HINT_NO_HOOK',
    'interrupt.draftDiscarded': 'DRAFT_DISCARDED',
    'interrupt.revoke': 'REVOKE_BTN',
    'interrupt.status.pending': 'ST_PENDING',
    'interrupt.status.consumed': 'ST_CONSUMED',
};

/**
 * 深度比較。模組在 vm 沙箱裡執行，沙箱裡建立的物件與陣列原型和這裡不是同一個 realm，
 * deepStrictEqual 會因此判定「結構相同但不是同一類」，所以先規範成普通資料再比較
 */
function same(actual, expected, message) {
    const plain = (value) => (value === undefined ? undefined : JSON.parse(JSON.stringify(value)));
    assert.deepEqual(plain(actual), plain(expected), message);
}

/** 載入一個模組檔案，回傳它掛在 window.MCPFeedback 上的東西 */
function load(file, { i18n = true } = {}) {
    const sandbox = { console: { log() {}, warn() {}, error() {} } };
    sandbox.window = sandbox;
    if (i18n) {
        sandbox.i18nManager = {
            t(key, params) {
                const text = TRANSLATIONS[key];
                if (text === undefined) {
                    return typeof params === 'string' ? params : key;
                }
                let result = text;
                if (params && typeof params === 'object') {
                    for (const [name, value] of Object.entries(params)) {
                        result = result.split(`{${name}}`).join(value);
                    }
                }
                return result;
            },
        };
    }
    const filename = path.join(MODULES, file);
    vm.runInNewContext(fs.readFileSync(filename, 'utf8'), sandbox, { filename });
    return sandbox.MCPFeedback;
}

/** 可手動推進時間的假計時器 */
class FakeTimers {
    constructor() {
        this.t = 0;
        this.nextId = 1;
        this.intervals = new Map();
        this.timeouts = new Map();
        this.intervalsCreated = 0;
        this.now = () => this.t;
        this.setInterval = (fn, ms) => {
            const id = this.nextId++;
            this.intervalsCreated++;
            this.intervals.set(id, { fn, ms, next: this.t + ms });
            return id;
        };
        this.clearInterval = (id) => this.intervals.delete(id);
        this.setTimeout = (fn, ms) => {
            const id = this.nextId++;
            this.timeouts.set(id, { fn, next: this.t + ms });
            return id;
        };
        this.clearTimeout = (id) => this.timeouts.delete(id);
    }

    advance(ms) {
        const end = this.t + ms;
        for (;;) {
            const due = [];
            for (const [id, timer] of this.intervals) due.push({ kind: 'i', id, timer });
            for (const [id, timer] of this.timeouts) due.push({ kind: 't', id, timer });
            const next = due
                .filter((d) => d.timer.next <= end)
                .sort((a, b) => a.timer.next - b.timer.next)[0];
            if (!next) break;
            this.t = next.timer.next;
            if (next.kind === 'i') {
                next.timer.next += next.timer.ms;
            } else {
                this.timeouts.delete(next.id);
            }
            next.timer.fn();
        }
        this.t = end;
    }

    get api() {
        return {
            now: this.now,
            setInterval: this.setInterval,
            clearInterval: this.clearInterval,
            setTimeout: this.setTimeout,
            clearTimeout: this.clearTimeout,
        };
    }
}

// ---------------------------------------------------------------- 假 DOM

class FakeElement {
    constructor(id) {
        this.id = id;
        this.style = {};
        this.children = [];
        this.attributes = {};
        this.listeners = {};
        this.disabled = false;
        this.placeholder = '';
        this.value = '';
        this.className = '';
        this._text = '';
    }

    get textContent() {
        return this._text;
    }

    set textContent(value) {
        // 與真實 DOM 一致：設定 textContent 會清掉所有子節點
        this._text = String(value);
        this.children = [];
    }

    appendChild(child) {
        this.children.push(child);
        return child;
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    getAttribute(name) {
        return name in this.attributes ? this.attributes[name] : null;
    }

    removeAttribute(name) {
        delete this.attributes[name];
    }

    addEventListener(type, fn) {
        (this.listeners[type] = this.listeners[type] || []).push(fn);
    }

    click() {
        (this.listeners.click || []).forEach((fn) => fn());
    }

    /** 觸發事件監聽器；回傳事件物件，供檢查 preventDefault / stopPropagation 有沒有被呼叫 */
    dispatch(type, init = {}) {
        const event = {
            ...init,
            defaultPrevented: false,
            propagationStopped: false,
            preventDefault() {
                this.defaultPrevented = true;
            },
            stopPropagation() {
                this.propagationStopped = true;
            },
        };
        (this.listeners[type] || []).forEach((fn) => fn(event));
        return event;
    }
}

class FakeDocument {
    constructor(ids) {
        this.byId = {};
        ids.forEach((id) => {
            this.byId[id] = new FakeElement(id);
        });
    }

    getElementById(id) {
        return this.byId[id] || null;
    }

    createElement(tag) {
        const element = new FakeElement(null);
        element.tag = tag;
        return element;
    }
}

// ---------------------------------------------------------------- PendingSendManager

const WAITING = 'waiting_for_feedback';
const PENDING = 'pending_send';
const CONSTANTS = { FEEDBACK_WAITING: WAITING, FEEDBACK_PENDING_SEND: PENDING };

function makePending(overrides = {}) {
    const { PendingSendManager } = load('pending-send-manager.js');
    const timers = new FakeTimers();
    const ui = {
        state: WAITING,
        getFeedbackState() {
            return this.state;
        },
        setFeedbackState(state) {
            this.state = state;
        },
    };
    const view = {
        visible: false,
        seconds: null,
        sending: false,
        enabled: true,
        show() {
            this.visible = true;
        },
        hide() {
            this.visible = false;
        },
        setSeconds(n) {
            this.seconds = n;
            this.sending = false;
        },
        setSending() {
            this.sending = true;
        },
        setButtonsEnabled(enabled) {
            this.enabled = enabled;
        },
    };
    const calls = { sent: [], restored: [], recorded: [], notices: [], statusRequests: 0 };
    const manager = new PendingSendManager({
        send: (message) => {
            calls.sent.push(message);
            return overrides.sendOk !== false;
        },
        view,
        ui,
        constants: CONSTANTS,
        restoreDraft: (draft) => calls.restored.push(draft),
        recordMessage: (data) => calls.recorded.push(data),
        notify: (text, type) => calls.notices.push([text, type]),
        requestStatus: () => {
            calls.statusRequests++;
        },
        timers: timers.api,
    });
    return { manager, timers, ui, view, calls };
}

const DRAFT = { feedback: '你好', images: [{ name: 'a.png' }], submission_method: 'manual' };

test('撤回窗口：進入後顯示倒數並隨時間遞減', () => {
    const { manager, timers, ui, view } = makePending();

    manager.enter({ window: 5, remaining: 4.2 });

    assert.equal(ui.state, PENDING);
    assert.equal(view.visible, true);
    assert.equal(view.seconds, 5); // 4.2 秒向上取整
    timers.advance(1000);
    assert.equal(view.seconds, 4);
    timers.advance(3000);
    assert.equal(view.seconds, 1);
});

test('撤回窗口：倒數歸零後停止計時並顯示送出中，3 秒仍沒通知就問一次伺服器', () => {
    const { manager, timers, view, calls } = makePending();
    manager.enter({ window: 5, remaining: 1 });

    timers.advance(1200);

    assert.equal(view.sending, true);
    assert.equal(view.enabled, false);
    assert.equal(timers.intervals.size, 0);
    assert.equal(calls.statusRequests, 0);
    timers.advance(3000);
    assert.equal(calls.statusRequests, 1);
    timers.advance(10000);
    assert.equal(calls.statusRequests, 1);
});

test('撤回窗口：送達通知先到時不會再兜底查詢', () => {
    const { manager, timers, calls } = makePending();
    manager.enter({ window: 5, remaining: 1 });
    timers.advance(1200);

    manager.onDelivered();
    timers.advance(10000);

    assert.equal(calls.statusRequests, 0);
});

test('撤回窗口：重複對時不會重複建立計時器，並以伺服器剩餘秒數為準', () => {
    const { manager, timers, view } = makePending();
    manager.enter({ window: 5, remaining: 5 });
    timers.advance(2000);

    manager.enter({ window: 5, remaining: 2 }); // 伺服器說還剩 2 秒

    assert.equal(view.seconds, 2);
    assert.equal(timers.intervals.size, 1);
    assert.equal(timers.intervalsCreated, 2); // 第一次與重新對時各建一個，舊的已清掉
});

test('撤回窗口：送達後才記入會話歷史，且只記一次', () => {
    const { manager, calls, view } = makePending();
    manager.stashDraft(DRAFT);
    manager.enter({ window: 5, remaining: 3 });
    same(calls.recorded, []);

    manager.onDelivered();
    manager.onDelivered();

    same(calls.recorded, [DRAFT]);
    assert.equal(view.visible, false);
    assert.equal(manager.isActive(), false);
});

test('撤回窗口：撤回後內容放回輸入區、回到等待狀態、不記歷史', () => {
    const { manager, calls, ui, view } = makePending();
    manager.stashDraft(DRAFT);
    manager.enter({ window: 5, remaining: 3 });

    manager.onRetracted({ feedback: '你好' });

    assert.equal(ui.state, WAITING);
    same(calls.restored, [{ feedback: '你好', images: DRAFT.images }]);
    same(calls.recorded, []);
    same(calls.notices, [['RETRACTED', 'success']]);
    assert.equal(view.visible, false);
});

test('撤回窗口：窗口期間重新整理過（沒有本地暫存）時用伺服器帶回的原文', () => {
    const { manager, calls } = makePending();
    manager.enter({ window: 5, remaining: 3 });

    manager.onRetracted({ feedback: '伺服器保存的原文' });

    same(calls.restored, [{ feedback: '伺服器保存的原文', images: [] }]);
    same(calls.notices, [['RETRACTED_RELOAD', 'success']]);
});

test('撤回窗口：以本地暫存為準之前，伺服器原文優先（兩者應一致）', () => {
    const { manager, calls } = makePending();
    manager.stashDraft(DRAFT);
    manager.enter({ window: 5, remaining: 3 });

    manager.onRetracted({ feedback: '以伺服器為準' });

    assert.equal(calls.restored[0].feedback, '以伺服器為準');
});

test('撤回窗口：撤回與立即送出只發請求，且之後按鈕停用防止重複點擊', () => {
    const { manager, calls, view } = makePending();
    manager.enter({ window: 5, remaining: 3 });

    manager.retract();

    same(calls.sent, [{ type: 'retract_feedback' }]);
    assert.equal(view.enabled, false);

    manager.flush();
    same(calls.sent[1], { type: 'flush_feedback' });
});

test('撤回窗口：不在窗口內時點撤回或立即送出什麼都不發', () => {
    const { manager, calls } = makePending();

    manager.retract();
    manager.flush();

    same(calls.sent, []);
});

test('撤回窗口：請求發送失敗時恢復按鈕並提示', () => {
    const { manager, calls, view } = makePending({ sendOk: false });
    manager.enter({ window: 5, remaining: 3 });

    manager.retract();

    assert.equal(view.enabled, true);
    same(calls.notices, [['SEND_FAILED', 'error']]);
});

test('撤回窗口：窗口剛好結束時點撤回，提示來不及並向伺服器確認狀態', () => {
    const { manager, calls } = makePending();
    manager.enter({ window: 5, remaining: 3 });

    manager.onNotPending();

    same(calls.notices, [['TOO_LATE', 'warning']]);
    assert.equal(calls.statusRequests, 1);
});

test('撤回窗口：重新整理後依 status_update 恢復倒數', () => {
    const { manager, ui, view } = makePending();

    const pending = manager.syncFromStatus({
        status: 'waiting',
        pending_send: { window: 5, remaining: 2.5 },
    });

    assert.equal(pending, true);
    assert.equal(ui.state, PENDING);
    assert.equal(view.seconds, 3);
});

test('撤回窗口：伺服器已無待送出回饋且已送達（通知丟失）時補記歷史', () => {
    const { manager, calls, view } = makePending();
    manager.stashDraft(DRAFT);
    manager.enter({ window: 5, remaining: 3 });

    const pending = manager.syncFromStatus({ status: 'feedback_submitted' });

    assert.equal(pending, false);
    same(calls.recorded, [DRAFT]);
    assert.equal(view.visible, false);
});

test('撤回窗口：伺服器已無待送出回饋且未送達（撤回通知丟失）時回到等待並恢復草稿', () => {
    const { manager, calls, ui } = makePending();
    manager.stashDraft(DRAFT);
    manager.enter({ window: 5, remaining: 3 });

    manager.syncFromStatus({ status: 'waiting' });

    assert.equal(ui.state, WAITING);
    same(calls.restored, [{ feedback: '你好', images: DRAFT.images }]);
    same(calls.recorded, []);
});

test('撤回窗口：斷線期間到期送達，重連後的 status_update 補記歷史', () => {
    const { manager, calls } = makePending();
    manager.stashDraft(DRAFT);
    // 沒有 enter：連倒數條都沒來得及顯示就斷線了

    manager.syncFromStatus({ status: 'feedback_submitted' });

    same(calls.recorded, [DRAFT]);
});

test('撤回窗口：沒有暫存也沒有窗口時 status_update 什麼都不做', () => {
    const { manager, calls, ui } = makePending();

    manager.syncFromStatus({ status: 'waiting' });
    manager.syncFromStatus({ status: 'feedback_submitted' });

    same(calls.recorded, []);
    same(calls.restored, []);
    assert.equal(ui.state, WAITING);
});

test('撤回窗口：新會話重置後窗口與暫存都作廢', () => {
    const { manager, calls, timers, view } = makePending();
    manager.stashDraft(DRAFT);
    manager.enter({ window: 5, remaining: 3 });

    manager.reset();
    manager.onDelivered();

    same(calls.recorded, []);
    assert.equal(view.visible, false);
    assert.equal(timers.intervals.size, 0);
});

test('撤回窗口：剩餘秒數異常時當作已到期，不拋錯', () => {
    for (const remaining of [undefined, null, -3, 'abc', NaN]) {
        const { manager, view } = makePending();
        manager.enter({ window: 5, remaining });
        assert.equal(view.sending, true);
    }
});

test('撤回窗口：視圖在頁面缺少元素時回傳 null（舊模板不啟用功能）', () => {
    const { createPendingSendView } = load('pending-send-manager.js');

    assert.equal(createPendingSendView(new FakeDocument([])), null);
});

test('撤回窗口：DOM 視圖顯示翻譯後的倒數並綁定按鈕', () => {
    const { createPendingSendView } = load('pending-send-manager.js');
    const doc = new FakeDocument([
        'pendingSendBar',
        'pendingSendText',
        'pendingSendRetractBtn',
        'pendingSendFlushBtn',
    ]);
    const view = createPendingSendView(doc);
    const clicks = [];
    view.bind(() => clicks.push('retract'), () => clicks.push('flush'));

    view.setSeconds(4);
    view.hide();
    view.setButtonsEnabled(false);
    doc.byId.pendingSendRetractBtn.click();
    doc.byId.pendingSendFlushBtn.click();

    assert.equal(doc.byId.pendingSendText.textContent, '回饋將在 4 秒後送出');
    assert.equal(doc.byId.pendingSendBar.style.display, 'none');
    assert.equal(doc.byId.pendingSendRetractBtn.disabled, true);
    same(clicks, ['retract', 'flush']);
});

test('撤回窗口：i18n 沒載入時用繁中預設並替換參數', () => {
    const { createPendingSendView } = load('pending-send-manager.js', { i18n: false });
    const doc = new FakeDocument([
        'pendingSendBar',
        'pendingSendText',
        'pendingSendRetractBtn',
        'pendingSendFlushBtn',
    ]);

    createPendingSendView(doc).setSeconds(2);

    assert.equal(doc.byId.pendingSendText.textContent, '回饋將在 2 秒後送出');
});

// ---------------------------------------------------------------- InterruptManager

function makeInterrupt(overrides = {}) {
    const { InterruptManager } = load('interrupt-manager.js');
    const timers = new FakeTimers();
    const state = {
        text: overrides.text === undefined ? '先別改資料庫' : overrides.text,
        sent: [],
        notices: [],
        statusRequests: 0,
        cleared: 0,
        busyCalls: [],
        panelVisible: false,
        hint: '',
        rendered: null,
    };
    const view = {
        showPanel() {
            state.panelVisible = true;
        },
        hidePanel() {
            state.panelVisible = false;
        },
        setHint(text) {
            state.hint = text;
        },
        renderItems(items, onRevoke) {
            state.rendered = { items, onRevoke };
        },
        setBusy(on) {
            state.busyCalls.push(on);
        },
    };
    const manager = new InterruptManager({
        send: (message) => {
            state.sent.push(message);
            return overrides.sendOk !== false;
        },
        view,
        getText: () => state.text,
        clearText: () => {
            state.cleared++;
            state.text = '';
        },
        notify: (text, type) => state.notices.push([text, type]),
        requestStatus: () => {
            state.statusRequests++;
        },
        timers: timers.api,
    });
    return { manager, timers, state };
}

const WORKING_STATUS = {
    status: 'feedback_submitted',
    capabilities: { interrupt: true },
    interrupts: [],
    interrupt_hook_installed: true,
};

test('糾正：伺服器支援且回饋已送達時進入工作模式並顯示面板', () => {
    const { manager, state } = makeInterrupt();

    manager.syncFromStatus(WORKING_STATUS);

    assert.equal(state.panelVisible, true);
    assert.equal(state.hint, 'HINT_HOOK');
});

test('糾正：舊版伺服器沒有 capabilities 時完全不啟用', () => {
    const { manager, state } = makeInterrupt();

    manager.syncFromStatus({ status: 'feedback_submitted' });

    assert.equal(state.panelVisible, false);
});

test('糾正：離開已提交狀態時收起面板', () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(WORKING_STATUS);

    manager.syncFromStatus({ ...WORKING_STATUS, status: 'waiting' });

    assert.equal(state.panelVisible, false);
});

test('糾正：hook 沒裝時提示糾正只能在下一次呼叫時送達', () => {
    const { manager, state } = makeInterrupt();

    manager.syncFromStatus({ ...WORKING_STATUS, interrupt_hook_installed: false });

    assert.equal(state.hint, 'HINT_NO_HOOK');
});

test('糾正：hook 狀態未知時用中性提示', () => {
    const { manager, state } = makeInterrupt();

    manager.syncFromStatus({ ...WORKING_STATUS, interrupt_hook_installed: null });

    assert.equal(state.hint, 'HINT_HOOK');
});

test('糾正：發送時去掉首尾空白，回執到了才清空輸入框', () => {
    const { manager, state } = makeInterrupt({ text: '  先別改資料庫\n' });
    manager.syncFromStatus(WORKING_STATUS);

    manager.submit();

    same(state.sent, [{ type: 'submit_interrupt', text: '先別改資料庫' }]);
    assert.equal(state.cleared, 0);

    manager.handleMessage({
        type: 'interrupt_posted',
        item: { id: 'a', text: '先別改資料庫', status: 'pending' },
        interrupts: [{ id: 'a', text: '先別改資料庫', status: 'pending' }],
        interrupt_hook_installed: false,
    });

    assert.equal(state.cleared, 1);
    same(state.notices, [['POSTED', 'success']]);
    assert.equal(state.hint, 'HINT_NO_HOOK');
    assert.equal(state.rendered.items.length, 1);
});

test('糾正：空內容不發送並提示', () => {
    const { manager, state } = makeInterrupt({ text: '   ' });
    manager.syncFromStatus(WORKING_STATUS);

    manager.submit();

    same(state.sent, []);
    same(state.notices, [['EMPTY', 'warning']]);
});

test('糾正：等回執期間重複點擊不會重複發送，超時後允許重發', () => {
    const { manager, timers, state } = makeInterrupt();
    manager.syncFromStatus(WORKING_STATUS);

    manager.submit();
    manager.submit();
    assert.equal(state.sent.length, 1);

    timers.advance(9000);
    manager.submit();
    assert.equal(state.sent.length, 2);
});

test('糾正：發送失敗時提示並允許再次發送', () => {
    const { manager, state } = makeInterrupt({ sendOk: false });
    manager.syncFromStatus(WORKING_STATUS);

    manager.submit();
    manager.submit();

    assert.equal(state.sent.length, 2);
    same(state.notices[0], ['SEND_FAILED', 'error']);
});

test('糾正：被伺服器拒絕時保留輸入框內容', () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(WORKING_STATUS);
    manager.submit();

    manager.handleMessage({ type: 'interrupt_rejected', reason: 'empty' });

    assert.equal(state.cleared, 0);
    assert.equal(state.text, '先別改資料庫');
    same(state.notices, [['EMPTY', 'warning']]);
});

test('糾正：伺服器說時機不對時校正一次狀態', () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(WORKING_STATUS);

    manager.handleMessage({ type: 'interrupt_rejected', reason: 'not_submitted' });

    assert.equal(state.statusRequests, 1);
    same(state.notices, [['NOT_SUBMITTED', 'warning']]);
});

test('糾正：未知的拒絕原因也不會拋錯', () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(WORKING_STATUS);

    manager.handleMessage({ type: 'interrupt_rejected', reason: 'something_new' });

    assert.equal(state.notices.length, 1);
});

test('糾正：有待送達的糾正時輪詢，全部有結果後停止', () => {
    const { manager, timers, state } = makeInterrupt();
    manager.syncFromStatus({
        ...WORKING_STATUS,
        interrupts: [{ id: 'a', text: 'x', status: 'pending' }],
    });
    assert.equal(timers.intervals.size, 1);

    timers.advance(4500);
    same(
        state.sent.filter((m) => m.type === 'interrupt_status').length,
        2
    );

    manager.handleMessage({
        type: 'interrupt_update',
        interrupts: [{ id: 'a', text: 'x', status: 'consumed' }],
    });

    assert.equal(timers.intervals.size, 0);
});

test('糾正：重複同步不會重複建立輪詢計時器', () => {
    const { manager, timers } = makeInterrupt();
    const status = {
        ...WORKING_STATUS,
        interrupts: [{ id: 'a', text: 'x', status: 'pending' }],
    };

    manager.syncFromStatus(status);
    manager.syncFromStatus(status);
    manager.syncFromStatus(status);

    assert.equal(timers.intervalsCreated, 1);
});

test('糾正：離開工作模式時停止輪詢', () => {
    const { manager, timers } = makeInterrupt();
    manager.syncFromStatus({
        ...WORKING_STATUS,
        interrupts: [{ id: 'a', text: 'x', status: 'pending' }],
    });

    manager.syncFromStatus({ status: 'waiting', interrupts: [] });

    assert.equal(timers.intervals.size, 0);
});

test('糾正：撤銷結果依最終狀態給不同提示', () => {
    const cases = [
        ['revoked', 'REVOKED', 'success'],
        ['consumed', 'REVOKE_TOO_LATE', 'warning'],
        ['fallback', 'REVOKE_TOO_LATE', 'warning'],
        ['expired', 'REVOKE_GONE', 'warning'],
        ['missing', 'REVOKE_GONE', 'warning'],
    ];
    for (const [result, text, type] of cases) {
        const { manager, state } = makeInterrupt();
        manager.syncFromStatus(WORKING_STATUS);

        manager.handleMessage({
            type: 'interrupt_update',
            interrupts: [],
            revoke_result: result,
        });

        same(state.notices, [[text, type]], result);
    }
});

test('糾正：撤銷時對方正好在處理（pending）不提示，等輪詢看到最終狀態', () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(WORKING_STATUS);

    manager.handleMessage({
        type: 'interrupt_update',
        interrupts: [{ id: 'a', text: 'x', status: 'pending' }],
        revoke_result: 'pending',
    });

    same(state.notices, []);
});

test('糾正：撤銷請求送出的是糾正 id', () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus({
        ...WORKING_STATUS,
        interrupts: [{ id: 'abc', text: 'x', status: 'pending' }],
    });

    state.rendered.onRevoke('abc');

    same(state.sent.at(-1), { type: 'revoke_interrupt', id: 'abc' });
});

test('糾正：回饋送達後進入工作模式並顯示面板', () => {
    // 送達通知不帶 status_update：沒收到 syncFromStatus 也要能進入工作模式
    const { manager, state } = makeInterrupt({ text: '' });

    manager.onFeedbackDelivered();

    assert.equal(state.cleared, 0);
    assert.equal(state.panelVisible, true);
});

test('糾正：送達後收到狀態同步仍保持工作模式，結束後才收起', () => {
    const { manager, state } = makeInterrupt();
    manager.onFeedbackDelivered();

    manager.syncFromStatus(WORKING_STATUS);
    assert.equal(state.panelVisible, true);
    assert.equal(state.cleared, 0); // 仍在工作中，不會把輸入框裡的糾正清掉

    manager.syncFromStatus({ ...WORKING_STATUS, status: 'completed' });
    assert.equal(state.panelVisible, false);
});

test('糾正：新會話重置後面板收起、列表清空', () => {
    const { manager, timers, state } = makeInterrupt();
    manager.syncFromStatus({
        ...WORKING_STATUS,
        interrupts: [{ id: 'a', text: 'x', status: 'pending' }],
    });

    manager.reset();

    assert.equal(state.panelVisible, false);
    assert.equal(timers.intervals.size, 0);
    same(manager.items, []);
});

test('糾正：離開工作模式時清掉沒發送的糾正並提示', () => {
    const { manager, state } = makeInterrupt({ text: '寫到一半的糾正' });
    manager.syncFromStatus(WORKING_STATUS);

    // AI 回來重新呼叫了 interactive_feedback：上一輪的糾正已經沒有對象
    manager.syncFromStatus({ ...WORKING_STATUS, status: 'waiting' });

    assert.equal(state.cleared, 1);
    assert.equal(state.text, '');
    same(state.notices, [['DRAFT_DISCARDED', 'info']]);
});

test('糾正：離開工作模式時輸入框只有空白就悄悄清掉，不提示', () => {
    const { manager, state } = makeInterrupt({ text: '  \n ' });
    manager.syncFromStatus(WORKING_STATUS);

    manager.syncFromStatus({ ...WORKING_STATUS, status: 'waiting' });

    assert.equal(state.text, '');
    same(state.notices, []);
});

test('糾正：新會話重置時同樣清掉沒發送的糾正', () => {
    const { manager, state } = makeInterrupt({ text: '舊的糾正' });
    manager.syncFromStatus(WORKING_STATUS);

    manager.reset();

    assert.equal(state.text, '');
    same(state.notices, [['DRAFT_DISCARDED', 'info']]);
});

test('糾正：沒進入過工作模式時重置，不動輸入框也不提示', () => {
    const { manager, state } = makeInterrupt({ text: '別處的內容' });

    manager.reset();

    assert.equal(state.cleared, 0);
    same(state.notices, []);
});

test('糾正：等回執期間發送按鈕停用，回執、拒絕、超時、發送失敗後都會恢復', () => {
    const lastBusy = (state) => state.busyCalls.at(-1);

    // 回執到了
    let ctx = makeInterrupt();
    ctx.manager.syncFromStatus(WORKING_STATUS);
    ctx.manager.submit();
    assert.equal(lastBusy(ctx.state), true);
    ctx.manager.handleMessage({
        type: 'interrupt_posted',
        item: { id: 'a', text: 'x', status: 'pending' },
        interrupts: [{ id: 'a', text: 'x', status: 'pending' }],
    });
    assert.equal(lastBusy(ctx.state), false);

    // 被伺服器拒絕
    ctx = makeInterrupt();
    ctx.manager.syncFromStatus(WORKING_STATUS);
    ctx.manager.submit();
    ctx.manager.handleMessage({ type: 'interrupt_rejected', reason: 'too_long' });
    assert.equal(lastBusy(ctx.state), false);

    // 一直沒有回執：超時後恢復
    ctx = makeInterrupt();
    ctx.manager.syncFromStatus(WORKING_STATUS);
    ctx.manager.submit();
    assert.equal(lastBusy(ctx.state), true);
    ctx.timers.advance(9000);
    assert.equal(lastBusy(ctx.state), false);

    // 發送失敗
    ctx = makeInterrupt({ sendOk: false });
    ctx.manager.syncFromStatus(WORKING_STATUS);
    ctx.manager.submit();
    assert.equal(lastBusy(ctx.state), false);

    // 內容是空的：根本不會進入忙碌
    ctx = makeInterrupt({ text: ' ' });
    ctx.manager.syncFromStatus(WORKING_STATUS);
    ctx.manager.submit();
    same(ctx.state.busyCalls, []);
});

test('糾正：離開工作模式時發送按鈕恢復可用', () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(WORKING_STATUS);
    manager.submit();
    assert.equal(state.busyCalls.at(-1), true);

    manager.syncFromStatus({ ...WORKING_STATUS, status: 'waiting' });

    assert.equal(state.busyCalls.at(-1), false);
});

test('糾正：忽略不認識的訊息類型', () => {
    const { manager, state } = makeInterrupt();

    manager.handleMessage({ type: 'something_else' });

    same(state.notices, []);
});

// 糾正面板視圖依賴的頁面元素：缺任何一個，功能就不啟用
const INTERRUPT_VIEW_IDS = [
    'interruptPanel',
    'interruptHint',
    'interruptList',
    'interruptInput',
    'interruptSendBtn',
];

test('糾正 DOM：糾正文字只當純文字顯示，HTML 不會被解析', () => {
    const { createInterruptView } = load('interrupt-manager.js');
    const doc = new FakeDocument(INTERRUPT_VIEW_IDS);
    const view = createInterruptView(doc);
    const evil = '<img src=x onerror=alert(1)><script>alert(2)</script>';

    view.renderItems(
        [{ id: 'a', text: evil, status: 'pending', label: '待送達' }],
        () => {}
    );

    const row = doc.byId.interruptList.children[0];
    assert.equal(row.children[0].textContent, evil);
    assert.equal(row.children.length, 3); // 文字 + 狀態 + 撤銷按鈕
    assert.equal(row.getAttribute('data-status'), 'pending');
});

test('糾正 DOM：只有待送達的糾正有撤銷按鈕，點擊後按鈕停用並回報 id', () => {
    const { createInterruptView } = load('interrupt-manager.js');
    const doc = new FakeDocument(INTERRUPT_VIEW_IDS);
    const view = createInterruptView(doc);
    const revoked = [];

    view.renderItems(
        [
            { id: 'p', text: 'x', status: 'pending', label: 'L' },
            { id: 'c', text: 'y', status: 'consumed', label: 'L' },
        ],
        (id) => revoked.push(id)
    );

    const [pendingRow, consumedRow] = doc.byId.interruptList.children;
    assert.equal(consumedRow.children.length, 2);
    const button = pendingRow.children[2];
    button.click();
    assert.equal(button.disabled, true);
    same(revoked, ['p']);
});

test('糾正 DOM：重新渲染會清掉舊列表', () => {
    const { createInterruptView } = load('interrupt-manager.js');
    const doc = new FakeDocument(INTERRUPT_VIEW_IDS);
    const view = createInterruptView(doc);
    const item = { id: 'a', text: 'x', status: 'consumed', label: 'L' };

    view.renderItems([item, item], () => {});
    view.renderItems([item], () => {});

    assert.equal(doc.byId.interruptList.children.length, 1);
});

test('糾正 DOM：點發送按鈕、或在輸入框按 Ctrl/Cmd+Enter 都會發送，並擋住頁面全域的 Ctrl+Enter', () => {
    const { createInterruptView } = load('interrupt-manager.js');
    const doc = new FakeDocument(INTERRUPT_VIEW_IDS);
    const view = createInterruptView(doc);
    let submitted = 0;
    view.bind(() => {
        submitted++;
    });

    doc.byId.interruptSendBtn.click();
    assert.equal(submitted, 1);

    const ctrlEnter = doc.byId.interruptInput.dispatch('keydown', { key: 'Enter', ctrlKey: true });
    assert.equal(submitted, 2);
    assert.equal(ctrlEnter.defaultPrevented, true);
    // 全域的 Ctrl+Enter 是「提交回饋」：不擋住的話會再跳一次「回饋已提交」的警告
    assert.equal(ctrlEnter.propagationStopped, true);

    doc.byId.interruptInput.dispatch('keydown', { key: 'Enter', metaKey: true });
    assert.equal(submitted, 3);
});

test('糾正 DOM：單獨的 Enter 與其他組合鍵不會發送，也不攔截事件', () => {
    const { createInterruptView } = load('interrupt-manager.js');
    const doc = new FakeDocument(INTERRUPT_VIEW_IDS);
    const view = createInterruptView(doc);
    let submitted = 0;
    view.bind(() => {
        submitted++;
    });

    const plainEnter = doc.byId.interruptInput.dispatch('keydown', { key: 'Enter' });
    doc.byId.interruptInput.dispatch('keydown', { key: 'a', ctrlKey: true });

    assert.equal(submitted, 0);
    assert.equal(plainEnter.defaultPrevented, false); // 單獨的 Enter 仍是換行
    assert.equal(plainEnter.propagationStopped, false);
});

test('糾正 DOM：忙碌時發送按鈕停用，結束後恢復', () => {
    const { createInterruptView } = load('interrupt-manager.js');
    const doc = new FakeDocument(INTERRUPT_VIEW_IDS);
    const view = createInterruptView(doc);

    view.setBusy(true);
    assert.equal(doc.byId.interruptSendBtn.disabled, true);

    view.setBusy(false);
    assert.equal(doc.byId.interruptSendBtn.disabled, false);
});

test('糾正 DOM：缺少任何一個元素都回傳 null（舊模板不啟用功能）', () => {
    const { createInterruptView } = load('interrupt-manager.js');

    assert.equal(createInterruptView(new FakeDocument([])), null);
    for (const missing of INTERRUPT_VIEW_IDS) {
        const ids = INTERRUPT_VIEW_IDS.filter((id) => id !== missing);
        assert.equal(createInterruptView(new FakeDocument(ids)), null, missing);
    }
});

// ---------------------------------------------------------------- 自動提交倒數（app.js）

/**
 * 載入真正的 time-utils.js 與 app.js（同一個沙箱；倒數用全域的 setInterval，所以注入假計時器），
 * 再建出只帶自動提交相關依賴的 FeedbackApp。用 Object.create 繞過建構函式：
 * 它會初始化一大堆與倒數無關的模組
 */
function makeAutoSubmitApp(settingOverrides = {}) {
    const timers = new FakeTimers();
    const sandbox = {
        console: { log() {}, warn() {}, error() {} },
        setInterval: timers.setInterval,
        clearInterval: timers.clearInterval,
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    for (const file of ['utils/time-utils.js', '../app.js']) {
        const filename = path.join(MODULES, file);
        vm.runInContext(fs.readFileSync(filename, 'utf8'), sandbox, { filename });
    }
    sandbox.MCPFeedback.Utils.CONSTANTS = CONSTANTS;

    const settings = {
        autoSubmitEnabled: true,
        autoSubmitPromptId: 'p1',
        autoSubmitTimeout: 120,
        ...settingOverrides,
    };
    const ui = { state: WAITING };
    const calls = { submitted: 0 };

    const app = Object.create(sandbox.MCPFeedback.FeedbackApp.prototype);
    app.currentSessionId = 'session-A';
    app.settingsManager = {
        get: (key) => settings[key],
        set: (key, value) => {
            settings[key] = value;
        },
    };
    app.promptManager = {
        getPromptById: (id) =>
            ['p1', 'p2'].includes(id) ? { id, isAutoSubmit: true, content: '繼續' } : null,
    };
    app.uiManager = { getFeedbackState: () => ui.state };
    // 倒數條與設定頁標籤的顯示與這些案例無關
    app.showCountdownDisplay = () => {};
    app.hideCountdownDisplay = () => {};
    app.updateCountdownDisplay = () => {};
    app.updateCountdownPauseState = () => {};
    app.updateAutoSubmitStatus = () => {};
    // 到期時真實流程會提交回饋並停止倒數；這裡只記次數，要不要停止由各案例自己決定
    app.performAutoSubmit = () => {
        calls.submitted++;
    };
    app.initializeAutoSubmitManager();

    return {
        app,
        timers,
        settings,
        ui,
        calls,
        remaining: () => app.autoSubmitManager.countdown.getRemainingTime(),
    };
}

test('自動提交倒數：同一會話重複的 waiting 狀態推送不會重置倒數', () => {
    const { app, timers, remaining, calls } = makeAutoSubmitApp();
    app._originalCheckAndStartAutoSubmit();
    timers.advance(70 * 1000);
    assert.equal(remaining(), 50);

    // WebSocket 重連、伺服器補發狀態等，都會讓頁面再檢查一次
    app._originalCheckAndStartAutoSubmit();
    app._originalCheckAndStartAutoSubmit();

    assert.equal(remaining(), 50);
    assert.equal(timers.intervalsCreated, 1, '不能重建計時器');
    timers.advance(50 * 1000);
    assert.equal(calls.submitted, 1);
});

test('自動提交倒數：伺服器每個心跳都補發狀態時，倒數仍能走完並自動提交', () => {
    // Cursor 取消調用、或軟超時返回後沒人接續時，伺服器每個心跳（60 秒）補發一次 waiting 狀態；
    // 以前每次都把倒數歸零，大於等於 60 秒的倒數永遠到不了 0
    const { app, timers, calls } = makeAutoSubmitApp();
    app._originalCheckAndStartAutoSubmit();

    timers.advance(60 * 1000);
    app._originalCheckAndStartAutoSubmit();
    timers.advance(60 * 1000);

    assert.equal(calls.submitted, 1);
});

test('自動提交倒數：新會話重新開始倒數', () => {
    const { app, timers, remaining } = makeAutoSubmitApp();
    app._originalCheckAndStartAutoSubmit();
    timers.advance(70 * 1000);

    app.currentSessionId = 'session-B';
    app._originalCheckAndStartAutoSubmit();

    assert.equal(remaining(), 120);
    assert.equal(timers.intervalsCreated, 2);
});

test('自動提交倒數：修改倒數時間或提示詞後重新開始倒數', () => {
    const { app, timers, settings, remaining } = makeAutoSubmitApp();
    app._originalCheckAndStartAutoSubmit();
    timers.advance(70 * 1000);

    settings.autoSubmitTimeout = 60;
    app._originalCheckAndStartAutoSubmit();
    assert.equal(remaining(), 60);

    timers.advance(10 * 1000);
    settings.autoSubmitPromptId = 'p2';
    app._originalCheckAndStartAutoSubmit();
    assert.equal(remaining(), 60);
    assert.equal(app.autoSubmitManager.currentPromptId, 'p2');
});

test('自動提交倒數：暫停中的倒數不會被重複推送重置或恢復', () => {
    const { app, timers, remaining } = makeAutoSubmitApp();
    app._originalCheckAndStartAutoSubmit();
    timers.advance(30 * 1000);
    app.autoSubmitManager.pause();

    app._originalCheckAndStartAutoSubmit();

    assert.equal(app.autoSubmitManager.countdown.isPaused(), true);
    assert.equal(remaining(), 90);
    timers.advance(60 * 1000);
    assert.equal(remaining(), 90, '暫停期間不走時間');
});

test('自動提交倒數：倒數走完卻沒被停止時，下一次檢查會重新啟動', () => {
    const { app, timers, remaining, calls } = makeAutoSubmitApp();
    app._originalCheckAndStartAutoSubmit();
    timers.advance(120 * 1000);
    assert.equal(calls.submitted, 1);

    app._originalCheckAndStartAutoSubmit();

    assert.equal(remaining(), 120);
});

test('自動提交倒數：停止後同一會話再進入等待會重新啟動（撤回後恢復等待）', () => {
    const { app, remaining } = makeAutoSubmitApp();
    app._originalCheckAndStartAutoSubmit();
    app.autoSubmitManager.stop();

    app._originalCheckAndStartAutoSubmit();

    assert.equal(remaining(), 120);
});

test('自動提交倒數：不在等待回饋狀態或自動提交被關閉時停止倒數', () => {
    const { app, ui, settings } = makeAutoSubmitApp();
    app._originalCheckAndStartAutoSubmit();
    assert.ok(app.autoSubmitManager.countdown);

    ui.state = PENDING;
    app._originalCheckAndStartAutoSubmit();
    assert.equal(app.autoSubmitManager.countdown, null);

    ui.state = WAITING;
    app._originalCheckAndStartAutoSubmit();
    assert.ok(app.autoSubmitManager.countdown);

    settings.autoSubmitEnabled = false;
    app._originalCheckAndStartAutoSubmit();
    assert.equal(app.autoSubmitManager.countdown, null);
});

// ---------------------------------------------------------------- 提交後的表單與糾正面板（app.js）

/**
 * 載入真正的 app.js，建出只帶提交相關依賴的 FeedbackApp：
 * 驗證提交後表單怎麼處理、新會話時怎麼清空，以及回饋送達後糾正面板的接線
 */
function makeSubmitApp({ sendOk = true, interruptSupported = true } = {}) {
    const sandbox = { console: { log() {}, warn() {}, error() {} } };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    for (const file of ['utils/time-utils.js', '../app.js']) {
        const filename = path.join(MODULES, file);
        vm.runInContext(fs.readFileSync(filename, 'utf8'), sandbox, { filename });
    }
    const constants = {
        FEEDBACK_WAITING: WAITING,
        FEEDBACK_PROCESSING: 'processing',
        FEEDBACK_SUBMITTED: 'feedback_submitted',
        FEEDBACK_PENDING_SEND: PENDING,
        MESSAGE_SUCCESS: 'success',
        MESSAGE_WARNING: 'warning',
        MESSAGE_ERROR: 'error',
    };
    sandbox.MCPFeedback.Utils.CONSTANTS = constants;
    sandbox.MCPFeedback.Utils.showMessage = () => {};

    const ui = { state: WAITING };
    const calls = { sent: [], resetForm: [], clearImages: 0, delivered: 0 };
    const app = Object.create(sandbox.MCPFeedback.FeedbackApp.prototype);
    app.serverCapabilities = interruptSupported ? { interrupt: true } : {};
    app.pendingSendManager = null;
    app.autoSubmitManager = null;
    app.uiManager = {
        getFeedbackState: () => ui.state,
        setFeedbackState: (state) => {
            ui.state = state;
        },
        setLastSubmissionTime: () => {},
        resetFeedbackForm: (clearText) => calls.resetForm.push(clearText),
    };
    app.imageHandler = {
        clearImages: () => {
            calls.clearImages++;
        },
    };
    app.interruptManager = {
        onFeedbackDelivered: () => {
            calls.delivered++;
        },
    };
    app.webSocketManager = {
        send: (message) => {
            calls.sent.push(message);
            return sendOk;
        },
        stopSessionTimeout: () => {},
    };
    app.recordUserMessage = () => {};
    app.renderCallInterruptedBanner = () => {};
    app.updateSummaryStatus = () => {};
    return { app, ui, calls, constants };
}

test('提交回饋：發送成功後文字與圖片都先留著，不清空圖片', () => {
    const { app, calls } = makeSubmitApp();
    const images = [{ name: 'a.png', data: 'xxx' }];

    app.submitFeedbackInternal({
        feedback: '看這張圖',
        images,
        settings: {},
        submission_method: 'manual',
    });

    assert.equal(calls.sent.length, 1);
    assert.equal(calls.sent[0].type, 'submit_feedback');
    same(calls.sent[0].images, images);
    same(calls.resetForm, [false]); // false：不清空文字
    assert.equal(calls.clearImages, 0, '圖片要和文字一樣先留著，等下一個會話才清');
});

test('提交回饋：發送失敗時恢復等待狀態，表單與圖片都不動', () => {
    const { app, ui, calls } = makeSubmitApp({ sendOk: false });

    app.submitFeedbackInternal({
        feedback: 'x',
        images: [{ name: 'a.png' }],
        settings: {},
        submission_method: 'manual',
    });

    assert.equal(ui.state, WAITING);
    same(calls.resetForm, []);
    assert.equal(calls.clearImages, 0);
});

test('新會話：上一輪已送出的文字與圖片一起清掉', () => {
    const { app, calls } = makeSubmitApp();

    app.clearFeedback();

    same(calls.resetForm, [true]); // true：連文字一起清
    assert.equal(calls.clearImages, 1);
});

test('新會話：已提交、處理中、待送出時要清空表單，還在等待的草稿則保留', () => {
    const { app, ui, constants } = makeSubmitApp();

    for (const state of [
        constants.FEEDBACK_SUBMITTED,
        constants.FEEDBACK_PROCESSING,
        constants.FEEDBACK_PENDING_SEND,
    ]) {
        ui.state = state;
        assert.equal(app.shouldClearFeedbackOnNewSession(), true, state);
    }
    ui.state = WAITING;
    assert.equal(app.shouldClearFeedbackOnNewSession(), false);
});

test('回饋送達：伺服器支援糾正時顯示糾正面板，不碰回饋輸入框與圖片', () => {
    const { app, ui, calls, constants } = makeSubmitApp();

    app.handleFeedbackReceived({});

    assert.equal(ui.state, constants.FEEDBACK_SUBMITTED);
    assert.equal(calls.delivered, 1);
    same(calls.resetForm, []);
    assert.equal(calls.clearImages, 0);
});

test('回饋送達：伺服器不支援糾正時維持原行為，不進入糾正模式', () => {
    const { app, calls } = makeSubmitApp({ interruptSupported: false });

    app.handleFeedbackReceived({});

    assert.equal(calls.delivered, 0);
});
