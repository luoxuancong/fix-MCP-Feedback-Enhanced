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
    'interrupt.hintIdle': 'HINT_IDLE',
    'interrupt.revoke': 'REVOKE_BTN',
    'interrupt.status.pending': 'ST_PENDING',
    'interrupt.status.consumed': 'ST_CONSUMED',
    'interrupt.imageRemove': 'IMG_REMOVE',
    'interrupt.imageOnly': 'IMG_ONLY',
    'interrupt.imageCount': 'IMG_COUNT {count}',
    'interrupt.imageLimit': 'IMG_LIMIT {max}',
    'interrupt.imageTypeUnsupported': 'IMG_TYPE {filename}',
    'interrupt.imageTotalTooLarge': 'IMG_TOTAL {limit}',
    'interrupt.imageUnsupported': 'IMG_UNSUPPORTED',
    'interrupt.badImage': 'BAD_IMAGE',
    'interrupt.tooManyImages': 'TOO_MANY_IMAGES',
    'interrupt.imageTooLarge': 'IMAGE_TOO_LARGE',
    'fileUpload.fileSizeExceeded': 'FILE_TOO_BIG {limit} {filename}',
    'fileUpload.processingFailed': 'PROCESS_FAILED',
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

    // 只實作用到的 toggle / contains，類名存在 className 字串裡，與真實 DOM 一致
    get classList() {
        const element = this;
        const names = () => String(element.className).split(/\s+/).filter(Boolean);
        return {
            contains: (name) => names().includes(name),
            toggle: (name, force) => {
                const current = names();
                const on = force === undefined ? !current.includes(name) : Boolean(force);
                const next = current.filter((item) => item !== name);
                if (on) {
                    next.push(name);
                }
                element.className = next.join(' ');
                return on;
            },
        };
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
        // 發送按鈕是否可用（AI 不在工作時為 false）；null 表示還沒設定過
        sendEnabled: null,
        hint: '',
        rendered: null,
        // 附圖：入口是否開啟、最近一次渲染的縮圖、縮圖渲染次數
        imagesEnabled: null,
        imagesRendered: null,
        imageRenders: 0,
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
        setSendEnabled(on) {
            state.sendEnabled = on;
        },
        setImagesEnabled(on) {
            state.imagesEnabled = on;
        },
        renderImages(images, onRemove) {
            // 複製一份：管理器會原地增刪自己的陣列，不複製的話先前的快照會跟著變
            state.imagesRendered = { images: images.slice(), onRemove };
            state.imageRenders++;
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
        getImageLimit: () => overrides.imageLimit || 0,
        readFile: overrides.readFile || ((file) => Promise.resolve(`B64:${file.name}`)),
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

// 需求變更：面板常駐，不再隨 AI 工作階段結束而收起（否則寫到一半的糾正會跟著被藏起來）
test('糾正：離開已提交狀態後面板仍在，改為待機：換成說明提示、發送停用', () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(WORKING_STATUS);
    assert.equal(state.sendEnabled, true);

    manager.syncFromStatus({ ...WORKING_STATUS, status: 'waiting' });

    assert.equal(state.panelVisible, true);
    assert.equal(state.hint, 'HINT_IDLE');
    assert.equal(state.sendEnabled, false);
});

test('糾正：伺服器支援但回饋還沒送出時，面板一開始就顯示（待機）', () => {
    const { manager, state } = makeInterrupt();

    manager.syncFromStatus({ status: 'waiting', capabilities: { interrupt: true }, interrupts: [] });

    assert.equal(state.panelVisible, true);
    assert.equal(state.hint, 'HINT_IDLE');
    assert.equal(state.sendEnabled, false);
});

test('糾正：伺服器降級為不支援時面板才收起', () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(WORKING_STATUS);
    assert.equal(state.panelVisible, true);

    manager.syncFromStatus({ status: 'feedback_submitted' });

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

test('糾正：送達後收到狀態同步仍保持工作模式，結束後轉為待機（面板仍在）', () => {
    const { manager, state } = makeInterrupt();
    manager.onFeedbackDelivered();

    manager.syncFromStatus(WORKING_STATUS);
    assert.equal(state.panelVisible, true);
    assert.equal(state.sendEnabled, true);
    assert.equal(state.cleared, 0); // 仍在工作中，不會把輸入框裡的糾正清掉

    manager.syncFromStatus({ ...WORKING_STATUS, status: 'completed' });
    assert.equal(state.panelVisible, true);
    assert.equal(state.sendEnabled, false);
    assert.equal(state.cleared, 0);
});

test('糾正：新會話重置後列表清空、輪詢停止，面板仍在並轉為待機', () => {
    const { manager, timers, state } = makeInterrupt();
    manager.syncFromStatus({
        ...WORKING_STATUS,
        interrupts: [{ id: 'a', text: 'x', status: 'pending' }],
    });

    manager.reset();

    assert.equal(state.panelVisible, true);
    assert.equal(state.sendEnabled, false);
    assert.equal(timers.intervals.size, 0);
    same(manager.items, []);
    same(state.rendered.items, []);
});

// 需求變更：以前離開工作階段會清掉沒發送的糾正並提示（interrupt.draftDiscarded），
// 現在草稿一律保留，由使用者自己決定發送或刪除
test('糾正：離開工作模式時保留沒發送的糾正，不清空也不提示', () => {
    const { manager, state } = makeInterrupt({ text: '寫到一半的糾正' });
    manager.syncFromStatus(WORKING_STATUS);

    // AI 回來重新呼叫了 interactive_feedback：寫到一半的內容原樣留在面板裡
    manager.syncFromStatus({ ...WORKING_STATUS, status: 'waiting' });

    assert.equal(state.cleared, 0);
    assert.equal(state.text, '寫到一半的糾正');
    same(state.notices, []);
    assert.equal(state.panelVisible, true);
});

test('糾正：新會話重置時同樣保留沒發送的糾正', () => {
    const { manager, state } = makeInterrupt({ text: '舊的糾正' });
    manager.syncFromStatus(WORKING_STATUS);

    manager.reset();

    assert.equal(state.cleared, 0);
    assert.equal(state.text, '舊的糾正');
    same(state.notices, []);
});

test('糾正：保留下來的草稿在下一輪 AI 工作時可以直接發送', () => {
    const { manager, state } = makeInterrupt({ text: '寫到一半的糾正' });
    manager.syncFromStatus(WORKING_STATUS);
    manager.syncFromStatus({ ...WORKING_STATUS, status: 'waiting' });
    manager.reset();
    assert.equal(state.sendEnabled, false);

    manager.syncFromStatus(WORKING_STATUS);
    assert.equal(state.sendEnabled, true);
    manager.submit();

    same(state.sent, [{ type: 'submit_interrupt', text: '寫到一半的糾正' }]);
});

test('糾正：AI 不在工作時發送被擋下，提示原因，草稿與輸入框都不動', () => {
    const { manager, state } = makeInterrupt({ text: '想先寫好' });
    manager.syncFromStatus({ status: 'waiting', capabilities: { interrupt: true }, interrupts: [] });

    manager.submit();

    same(state.sent, []);
    same(state.notices, [['HINT_IDLE', 'warning']]);
    assert.equal(state.cleared, 0);
    assert.equal(state.text, '想先寫好');
    same(state.busyCalls, []); // 沒有進入等回執的忙碌狀態
});

test('糾正：發送後 AI 先回來、回執才到：按鈕保持停用，列表與面板照常更新', () => {
    const { manager, state } = makeInterrupt({ text: '剛發的糾正' });
    manager.syncFromStatus(WORKING_STATUS);
    manager.submit();
    assert.equal(state.busyCalls.at(-1), true);

    manager.syncFromStatus({ ...WORKING_STATUS, status: 'waiting' });
    manager.handleMessage({
        type: 'interrupt_posted',
        item: { id: 'a', text: '剛發的糾正', status: 'pending' },
        interrupts: [{ id: 'a', text: '剛發的糾正', status: 'pending' }],
    });

    assert.equal(state.busyCalls.at(-1), false);
    assert.equal(state.sendEnabled, false);
    assert.equal(state.panelVisible, true);
    assert.equal(state.rendered.items.length, 1);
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

// ---------------------------------------------------------------- 糾正附圖

// 伺服器支援糾正附圖時多一個能力標記；WORKING_STATUS 代表還不認識附圖的舊版伺服器
const IMAGE_STATUS = {
    ...WORKING_STATUS,
    capabilities: { interrupt: true, interrupt_images: true },
};
const MB = 1024 * 1024;

function fakeFile(name, size, type = 'image/png') {
    return { name, size, type };
}

test('糾正附圖：伺服器告知支援時開啟附圖入口，舊版伺服器不開', () => {
    const modern = makeInterrupt();
    modern.manager.syncFromStatus(IMAGE_STATUS);
    assert.equal(modern.state.imagesEnabled, true);

    const legacy = makeInterrupt();
    legacy.manager.syncFromStatus(WORKING_STATUS);
    assert.equal(legacy.state.imagesEnabled, false);

    // 同一個頁面連上重啟後的新伺服器：入口跟著開
    legacy.manager.syncFromStatus(IMAGE_STATUS);
    assert.equal(legacy.state.imagesEnabled, true);
});

test('糾正附圖：舊版伺服器上添加圖片只提示，不收下圖片', async () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(WORKING_STATUS);

    await manager.addFiles([fakeFile('a.png', 1000)]);

    same(state.notices, [['IMG_UNSUPPORTED', 'warning']]);
    assert.equal(manager.images.length, 0);
});

// 需求變更：以前不在工作階段時忽略添加；面板常駐後，圖片和文字一樣當作草稿保留
test('糾正附圖：不在 AI 工作階段時也能添加，當作草稿保留，進入工作後隨糾正一起發送', async () => {
    const { manager, state } = makeInterrupt({ text: '' });
    manager.syncFromStatus({ ...IMAGE_STATUS, status: 'waiting' });

    await manager.addFiles([fakeFile('a.png', 1000)]);

    assert.equal(manager.images.length, 1);
    same(state.notices, []);

    manager.syncFromStatus(IMAGE_STATUS);
    manager.submit();

    assert.equal(state.sent.length, 1);
    assert.equal(state.sent[0].images.length, 1);
});

test('糾正附圖：添加的圖片讀成 base64 並渲染縮圖', async () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(IMAGE_STATUS);

    await manager.addFiles([fakeFile('a.png', 1000), fakeFile('b.jpg', 2000, 'image/jpeg')]);

    same(state.imagesRendered.images, [
        { name: 'a.png', size: 1000, type: 'image/png', data: 'B64:a.png' },
        { name: 'b.jpg', size: 2000, type: 'image/jpeg', data: 'B64:b.jpg' },
    ]);
});

test('糾正附圖：可以移除單張圖片，越界的索引不處理', async () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(IMAGE_STATUS);
    await manager.addFiles([fakeFile('a.png', 1000), fakeFile('b.png', 2000)]);

    state.imagesRendered.onRemove(0);
    same(
        state.imagesRendered.images.map((image) => image.name),
        ['b.png']
    );

    const renders = state.imageRenders;
    state.imagesRendered.onRemove(5);
    state.imagesRendered.onRemove(-1);
    assert.equal(manager.images.length, 1);
    assert.equal(state.imageRenders, renders);
});

test('糾正附圖：不支援的類型只提示並略過，其他圖片照常添加', async () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(IMAGE_STATUS);

    await manager.addFiles([fakeFile('a.svg', 100, 'image/svg+xml'), fakeFile('b.png', 100)]);

    same(state.notices, [['IMG_TYPE a.svg', 'warning']]);
    same(
        manager.images.map((image) => image.name),
        ['b.png']
    );
});

test('糾正附圖：單張大小取頁面「圖片大小限制」與 5 MB 中較小的一個', async () => {
    // 頁面限制 1 MB：2 MB 的被擋
    let ctx = makeInterrupt({ imageLimit: MB });
    ctx.manager.syncFromStatus(IMAGE_STATUS);
    await ctx.manager.addFiles([fakeFile('big.png', 2 * MB), fakeFile('ok.png', MB)]);
    same(ctx.state.notices, [['FILE_TOO_BIG 1 MB big.png', 'warning']]);
    same(
        ctx.manager.images.map((image) => image.name),
        ['ok.png']
    );

    // 頁面不限制（0）：用糾正自己的 5 MB 上限
    ctx = makeInterrupt({ imageLimit: 0 });
    ctx.manager.syncFromStatus(IMAGE_STATUS);
    await ctx.manager.addFiles([fakeFile('six.png', 6 * MB), fakeFile('five.png', 5 * MB)]);
    same(ctx.state.notices, [['FILE_TOO_BIG 5 MB six.png', 'warning']]);
    same(
        ctx.manager.images.map((image) => image.name),
        ['five.png']
    );

    // 頁面設得比 5 MB 還大：也不能突破糾正自己的上限
    ctx = makeInterrupt({ imageLimit: 20 * MB });
    ctx.manager.syncFromStatus(IMAGE_STATUS);
    await ctx.manager.addFiles([fakeFile('six.png', 6 * MB)]);
    same(ctx.state.notices, [['FILE_TOO_BIG 5 MB six.png', 'warning']]);
    assert.equal(ctx.manager.images.length, 0);
});

test('糾正附圖：最多 5 張，多出的提示並略過', async () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(IMAGE_STATUS);

    await manager.addFiles(Array.from({ length: 6 }, (_, i) => fakeFile(`${i}.png`, 100)));

    assert.equal(manager.images.length, 5);
    same(state.notices, [['IMG_LIMIT 5', 'warning']]);

    // 已經滿了，再加一張結果相同
    await manager.addFiles([fakeFile('x.png', 100)]);
    assert.equal(manager.images.length, 5);
    assert.equal(state.notices.length, 2);
});

test('糾正附圖：總量超過 8 MB 時提示並略過後面的圖片', async () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(IMAGE_STATUS);

    await manager.addFiles([
        fakeFile('a.png', 4 * MB),
        fakeFile('b.png', 4 * MB),
        fakeFile('c.png', MB),
    ]);

    same(
        manager.images.map((image) => image.name),
        ['a.png', 'b.png']
    );
    same(state.notices, [['IMG_TOTAL 8 MB', 'warning']]);
});

test('糾正附圖：發送時帶上圖片，回執到了才清空', async () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(IMAGE_STATUS);
    await manager.addFiles([fakeFile('a.png', 1000)]);

    manager.submit();

    same(state.sent, [
        {
            type: 'submit_interrupt',
            text: '先別改資料庫',
            images: [{ name: 'a.png', size: 1000, type: 'image/png', data: 'B64:a.png' }],
        },
    ]);
    // 回執前保留：伺服器拒絕時還能原樣重發
    assert.equal(manager.images.length, 1);

    manager.handleMessage({
        type: 'interrupt_posted',
        item: { id: 'a', text: '先別改資料庫', status: 'pending', image_count: 1 },
        interrupts: [{ id: 'a', text: '先別改資料庫', status: 'pending', image_count: 1 }],
    });

    assert.equal(manager.images.length, 0);
    same(state.imagesRendered.images, []);
});

test('糾正附圖：沒有圖片時訊息不帶 images 欄位', () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(IMAGE_STATUS);

    manager.submit();

    same(state.sent, [{ type: 'submit_interrupt', text: '先別改資料庫' }]);
});

test('糾正附圖：只有圖片沒有文字也能發送', async () => {
    const { manager, state } = makeInterrupt({ text: '' });
    manager.syncFromStatus(IMAGE_STATUS);
    await manager.addFiles([fakeFile('a.png', 1000)]);

    manager.submit();

    assert.equal(state.sent.length, 1);
    assert.equal(state.sent[0].text, '');
    assert.equal(state.sent[0].images.length, 1);
    same(state.notices, []);
});

test('糾正附圖：文字和圖片都沒有時提示，不發送', () => {
    const { manager, state } = makeInterrupt({ text: '' });
    manager.syncFromStatus(IMAGE_STATUS);

    manager.submit();

    same(state.sent, []);
    same(state.notices, [['EMPTY', 'warning']]);
});

test('糾正附圖：被伺服器拒絕時保留文字與圖片，並提示對應原因', async () => {
    for (const [reason, notice] of [
        ['bad_image', 'BAD_IMAGE'],
        ['too_many_images', 'TOO_MANY_IMAGES'],
        ['image_too_large', 'IMAGE_TOO_LARGE'],
    ]) {
        const { manager, state } = makeInterrupt();
        manager.syncFromStatus(IMAGE_STATUS);
        await manager.addFiles([fakeFile('a.png', 1000)]);
        manager.submit();

        manager.handleMessage({ type: 'interrupt_rejected', reason });

        same(state.notices, [[notice, 'warning']], reason);
        assert.equal(manager.images.length, 1, reason);
        assert.equal(state.text, '先別改資料庫', reason);
    }
});

test('糾正附圖：離開工作階段時，沒發送的圖片連同文字一起保留，不清掉也不提示', async () => {
    const { manager, state } = makeInterrupt({ text: '待發送的文字' });
    manager.syncFromStatus(IMAGE_STATUS);
    await manager.addFiles([fakeFile('a.png', 1000)]);

    manager.syncFromStatus({ ...IMAGE_STATUS, status: 'waiting' });

    assert.equal(manager.images.length, 1);
    assert.equal(state.imagesRendered.images.length, 1);
    assert.equal(state.text, '待發送的文字');
    same(state.notices, []);
});

test('糾正附圖：新會話重置時同樣保留沒發送的圖片', async () => {
    const { manager, state } = makeInterrupt({ text: '' });
    manager.syncFromStatus(IMAGE_STATUS);
    await manager.addFiles([fakeFile('a.png', 1000)]);

    manager.reset();

    assert.equal(manager.images.length, 1);
    same(state.notices, []);
});

test('糾正附圖：讀取圖片期間離開工作階段時，圖片照常加入草稿', async () => {
    let finish;
    const { manager } = makeInterrupt({
        readFile: () =>
            new Promise((resolve) => {
                finish = resolve;
            }),
    });
    manager.syncFromStatus(IMAGE_STATUS);

    const adding = manager.addFiles([fakeFile('a.png', 1000)]);
    manager.syncFromStatus({ ...IMAGE_STATUS, status: 'waiting' });
    finish('B64');
    await adding;

    // 使用者選的圖片不因階段切換而丟：和文字一樣留在草稿裡，占著的額度也要還回去
    assert.equal(manager.images.length, 1);
    assert.equal(manager.readingCount, 0);
    assert.equal(manager.readingBytes, 0);
});

test('糾正附圖：讀取失敗時提示，不添加', async () => {
    const { manager, state } = makeInterrupt({
        readFile: () => Promise.reject(new Error('boom')),
    });
    manager.syncFromStatus(IMAGE_STATUS);

    await manager.addFiles([fakeFile('a.png', 1000)]);

    same(state.notices, [['PROCESS_FAILED', 'error']]);
    assert.equal(manager.images.length, 0);
});

test('糾正附圖：讀取尚未完成時再次添加，總量合併計算', async () => {
    const finish = [];
    const { manager, state } = makeInterrupt({
        readFile: (file) =>
            new Promise((resolve) => {
                finish.push(() => resolve(`B64:${file.name}`));
            }),
    });
    manager.syncFromStatus(IMAGE_STATUS);

    // 第一批還在讀取時，第二批加上去會超過 8 MB：不合併計算的話兩批都會放行，
    // 合起來可能超過 WebSocket 單幀上限而讓連線被關閉
    const first = manager.addFiles([fakeFile('a.png', 5 * MB)]);
    const second = manager.addFiles([fakeFile('b.png', 4 * MB)]);
    finish.forEach((done) => done());
    await Promise.all([first, second]);

    same(
        manager.images.map((image) => image.name),
        ['a.png']
    );
    same(state.notices, [['IMG_TOTAL 8 MB', 'warning']]);
    assert.equal(finish.length, 1, '被擋下的圖片不該去讀取');
});

test('糾正附圖：讀取尚未完成時再次添加，張數合併計算', async () => {
    const finish = [];
    const { manager, state } = makeInterrupt({
        readFile: (file) =>
            new Promise((resolve) => {
                finish.push(() => resolve(`B64:${file.name}`));
            }),
    });
    manager.syncFromStatus(IMAGE_STATUS);

    const files = (names) => names.map((name) => fakeFile(name, 100));
    const first = manager.addFiles(files(['a.png', 'b.png', 'c.png']));
    const second = manager.addFiles(files(['d.png', 'e.png', 'f.png']));
    finish.forEach((done) => done());
    await Promise.all([first, second]);

    // 一共 5 個位置：第二批只能再收兩張
    same(
        manager.images.map((image) => image.name),
        ['a.png', 'b.png', 'c.png', 'd.png', 'e.png']
    );
    same(state.notices, [['IMG_LIMIT 5', 'warning']]);
});

test('糾正附圖：讀取失敗後額度被還回，可以重新添加', async () => {
    let fail = true;
    const { manager, state } = makeInterrupt({
        readFile: (file) => (fail ? Promise.reject(new Error('boom')) : Promise.resolve(`B64:${file.name}`)),
    });
    manager.syncFromStatus(IMAGE_STATUS);

    // 兩張 4 MB 剛好占滿 8 MB 總量，然後讀取失敗
    await manager.addFiles([fakeFile('a.png', 4 * MB), fakeFile('b.png', 4 * MB)]);
    assert.equal(manager.images.length, 0);
    assert.equal(manager.readingCount, 0);
    assert.equal(manager.readingBytes, 0);

    fail = false;
    await manager.addFiles([fakeFile('c.png', 4 * MB), fakeFile('d.png', 4 * MB)]);

    assert.equal(manager.images.length, 2);
    // 只有第一次失敗的提示，第二次沒有被「總量超過上限」擋下
    same(state.notices, [['PROCESS_FAILED', 'error']]);
});

test('糾正附圖：伺服器降級為不支援時，已添加的圖片被清掉並提示', async () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(IMAGE_STATUS);
    await manager.addFiles([fakeFile('a.png', 1000)]);

    manager.syncFromStatus(WORKING_STATUS);

    assert.equal(manager.images.length, 0);
    same(state.imagesRendered.images, []);
    assert.equal(state.imagesEnabled, false);
    same(state.notices, [['IMG_UNSUPPORTED', 'warning']]);
});

test('糾正附圖：列表項標出圖片張數，只發圖片的糾正顯示說明文字', () => {
    const { manager, state } = makeInterrupt();

    manager.syncFromStatus({
        ...IMAGE_STATUS,
        interrupts: [
            { id: 'a', text: '有字有圖', status: 'consumed', image_count: 2 },
            { id: 'b', text: '', status: 'pending', image_count: 1 },
            { id: 'c', text: '純文字', status: 'consumed' },
        ],
    });

    const [withBoth, imageOnly, plain] = state.rendered.items;
    assert.equal(withBoth.text, '有字有圖');
    assert.equal(withBoth.imageLabel, 'IMG_COUNT 2');
    assert.equal(imageOnly.text, 'IMG_ONLY');
    assert.equal(imageOnly.imageLabel, 'IMG_COUNT 1');
    assert.equal(plain.text, '純文字');
    assert.equal(plain.imageLabel, '');
});

test('糾正附圖：送達狀態更新與輪詢不會重畫縮圖（避免縮圖閃爍）', async () => {
    const { manager, state } = makeInterrupt();
    manager.syncFromStatus(IMAGE_STATUS);
    await manager.addFiles([fakeFile('a.png', 1000)]);
    const renders = state.imageRenders;

    manager.syncFromStatus({
        ...IMAGE_STATUS,
        interrupts: [{ id: 'a', text: 'x', status: 'pending' }],
    });
    manager.handleMessage({ type: 'interrupt_update', interrupts: [] });

    assert.equal(state.imageRenders, renders);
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

test('糾正 DOM：發送按鈕停用時輸入框一起停用；忙碌與可發送兩個條件共同決定', () => {
    const { createInterruptView } = load('interrupt-manager.js');
    const doc = new FakeDocument(INTERRUPT_VIEW_IDS);
    const view = createInterruptView(doc);
    const { interruptSendBtn: sendBtn, interruptInput: input } = doc.byId;

    // AI 不在工作：按鈕按不了，輸入框也不能輸入
    view.setSendEnabled(false);
    assert.equal(sendBtn.disabled, true);
    assert.equal(input.disabled, true);

    // 待機期間回執結束（setBusy(false)）不能把按鈕和輸入框誤放開
    view.setBusy(true);
    view.setBusy(false);
    assert.equal(sendBtn.disabled, true);
    assert.equal(input.disabled, true);

    view.setSendEnabled(true);
    assert.equal(sendBtn.disabled, false);
    assert.equal(input.disabled, false);

    // 能發送但還在等回執：按鈕與輸入框都停用
    view.setBusy(true);
    assert.equal(sendBtn.disabled, true);
    assert.equal(input.disabled, true);
    view.setBusy(false);
    assert.equal(sendBtn.disabled, false);
    assert.equal(input.disabled, false);
});

test('糾正 DOM：停用輸入框不動裡面已有的草稿，能發送時接著用', () => {
    const { createInterruptView } = load('interrupt-manager.js');
    const doc = new FakeDocument(INTERRUPT_VIEW_IDS);
    const view = createInterruptView(doc);
    const input = doc.byId.interruptInput;

    view.setSendEnabled(true);
    input.value = '寫到一半的糾正';

    view.setSendEnabled(false);
    assert.equal(input.disabled, true);
    assert.equal(input.value, '寫到一半的糾正');

    view.setSendEnabled(true);
    assert.equal(input.disabled, false);
    assert.equal(input.value, '寫到一半的糾正');
});

test('糾正 DOM：能發送（AI 工作中）時面板排最上面，不能發送時排到回饋輸入區之後', () => {
    const { createInterruptView } = load('interrupt-manager.js');
    const doc = new FakeDocument(INTERRUPT_VIEW_IDS);
    const view = createInterruptView(doc);
    const panel = doc.byId.interruptPanel;
    const isLast = () => panel.classList.contains('interrupt-panel-last');

    // AI 不在工作：現在能填的是回饋輸入區，面板退到最後
    view.setSendEnabled(false);
    assert.equal(isLast(), true);

    // AI 開始工作：能填的換成糾正，面板回到最上面
    view.setSendEnabled(true);
    assert.equal(isLast(), false);

    // 重複同步同一個狀態不會疊加類名，也不會來回跳
    view.setSendEnabled(true);
    assert.equal(isLast(), false);
    view.setSendEnabled(false);
    view.setSendEnabled(false);
    assert.equal(isLast(), true);
    const classNames = panel.className.split(/\s+/).filter(Boolean);
    assert.equal(classNames.filter((name) => name === 'interrupt-panel-last').length, 1);
});

test('糾正 DOM：等回執的忙碌狀態不改變面板位置，面板原有的類名也保留', () => {
    const { createInterruptView } = load('interrupt-manager.js');
    const doc = new FakeDocument(INTERRUPT_VIEW_IDS);
    const view = createInterruptView(doc);
    const panel = doc.byId.interruptPanel;
    panel.className = 'interrupt-panel';

    // 工作中發送糾正：按鈕暫時停用，但現在能填的仍是糾正，面板不能跳到下面
    view.setSendEnabled(true);
    view.setBusy(true);
    assert.equal(panel.classList.contains('interrupt-panel-last'), false);
    view.setBusy(false);
    assert.equal(panel.classList.contains('interrupt-panel-last'), false);

    // 待機時回執結束也不會把面板拉回最上面
    view.setSendEnabled(false);
    view.setBusy(true);
    view.setBusy(false);
    assert.equal(panel.classList.contains('interrupt-panel-last'), true);

    // 排序只是多加一個類名，不覆蓋面板原有的樣式類
    assert.equal(panel.classList.contains('interrupt-panel'), true);
});

test('糾正 DOM：舊模板沒有附圖元素時，停用與恢復輸入框也不報錯', () => {
    const { createInterruptView } = load('interrupt-manager.js');
    const doc = new FakeDocument(INTERRUPT_VIEW_IDS);
    const view = createInterruptView(doc);

    assert.doesNotThrow(() => {
        view.setSendEnabled(false);
        view.setBusy(true);
        view.setBusy(false);
        view.setSendEnabled(true);
    });
    assert.equal(doc.byId.interruptInput.disabled, false);
});

test('糾正 DOM：發送時焦點在輸入框，回執後還給輸入框；沒有焦點或焦點已被別處拿走則不動', () => {
    const { createInterruptView } = load('interrupt-manager.js');
    const doc = new FakeDocument(INTERRUPT_VIEW_IDS);
    const view = createInterruptView(doc);
    const input = doc.byId.interruptInput;
    const other = {};
    let focusCalls = 0;
    doc.body = {};
    input.focus = () => {
        focusCalls++;
        doc.activeElement = input;
    };
    view.setSendEnabled(true);

    // 焦點在輸入框，輸入框被停用後瀏覽器把焦點丟回 body：回執後還給輸入框
    doc.activeElement = input;
    view.setBusy(true);
    doc.activeElement = doc.body;
    view.setBusy(false);
    assert.equal(focusCalls, 1);
    assert.equal(doc.activeElement, input);

    // 發送前焦點就不在輸入框（例如用滑鼠點發送按鈕）：不去搶焦點
    doc.activeElement = doc.body;
    view.setBusy(true);
    view.setBusy(false);
    assert.equal(focusCalls, 1);

    // 等回執期間使用者把焦點移到別處：不搶
    doc.activeElement = input;
    view.setBusy(true);
    doc.activeElement = other;
    view.setBusy(false);
    assert.equal(focusCalls, 1);
    assert.equal(doc.activeElement, other);

    // 回執後 AI 已不在工作、輸入框仍停用：不嘗試聚焦
    doc.activeElement = input;
    view.setBusy(true);
    view.setSendEnabled(false);
    doc.activeElement = doc.body;
    view.setBusy(false);
    assert.equal(focusCalls, 1);
    assert.equal(input.disabled, true);
});

test('糾正 DOM：缺少任何一個元素都回傳 null（舊模板不啟用功能）', () => {
    const { createInterruptView } = load('interrupt-manager.js');

    assert.equal(createInterruptView(new FakeDocument([])), null);
    for (const missing of INTERRUPT_VIEW_IDS) {
        const ids = INTERRUPT_VIEW_IDS.filter((id) => id !== missing);
        assert.equal(createInterruptView(new FakeDocument(ids)), null, missing);
    }
});

// 附圖相關的頁面元素：舊模板沒有，缺了只是不提供附圖，糾正本身不受影響
const INTERRUPT_IMAGE_IDS = ['interruptImageBtn', 'interruptImageInput', 'interruptImages'];

function makeImageView() {
    const { createInterruptView } = load('interrupt-manager.js');
    const doc = new FakeDocument([...INTERRUPT_VIEW_IDS, ...INTERRUPT_IMAGE_IDS]);
    return { doc, view: createInterruptView(doc) };
}

test('糾正 DOM：發送按鈕停用時添加圖片按鈕一起停用，已有的縮圖保留', () => {
    const { doc, view } = makeImageView();
    const imageBtn = doc.byId.interruptImageBtn;

    view.renderImages([{ name: 'a.png', size: 3, type: 'image/png', data: 'QUJD' }], () => {});

    view.setSendEnabled(false);
    assert.equal(imageBtn.disabled, true);
    assert.equal(doc.byId.interruptImages.children.length, 1);

    view.setSendEnabled(true);
    assert.equal(imageBtn.disabled, false);

    // 等回執期間同樣停用
    view.setBusy(true);
    assert.equal(imageBtn.disabled, true);
    view.setBusy(false);
    assert.equal(imageBtn.disabled, false);
    assert.equal(doc.byId.interruptImages.children.length, 1);
});

test('糾正 DOM：縮圖用 data URL 顯示，檔名只進屬性，不會被當成 HTML', () => {
    const { doc, view } = makeImageView();
    const evilName = '<img src=x onerror=alert(1)>.png';
    const removed = [];

    view.renderImages(
        [{ name: evilName, size: 3, type: 'image/png', data: 'QUJD' }],
        (index) => removed.push(index)
    );

    const [cell] = doc.byId.interruptImages.children;
    const [thumb, removeBtn] = cell.children;
    assert.equal(thumb.src, 'data:image/png;base64,QUJD');
    assert.equal(thumb.title, evilName);
    assert.equal(thumb.alt, evilName);
    assert.equal(removeBtn.textContent, 'IMG_REMOVE');
    removeBtn.click();
    same(removed, [0]);
});

test('糾正 DOM：重新渲染縮圖會清掉舊的，移除按鈕回報的是當前位置', () => {
    const { doc, view } = makeImageView();
    const removed = [];
    const images = [
        { name: 'a.png', size: 1, type: 'image/png', data: 'QQ==' },
        { name: 'b.png', size: 1, type: 'image/png', data: 'Qg==' },
    ];

    view.renderImages(images, () => {});
    view.renderImages(images, (index) => removed.push(index));

    const cells = doc.byId.interruptImages.children;
    assert.equal(cells.length, 2);
    cells[1].children[1].click();
    same(removed, [1]);
});

test('糾正 DOM：附圖入口隨伺服器能力開關，關閉時一併清掉縮圖', () => {
    const { doc, view } = makeImageView();

    view.setImagesEnabled(true);
    assert.equal(doc.byId.interruptImageBtn.style.display, '');
    view.renderImages([{ name: 'a.png', size: 1, type: 'image/png', data: 'QQ==' }], () => {});
    assert.equal(doc.byId.interruptImages.children.length, 1);

    view.setImagesEnabled(false);
    assert.equal(doc.byId.interruptImageBtn.style.display, 'none');
    assert.equal(doc.byId.interruptImages.children.length, 0);
});

test('糾正 DOM：點「添加圖片」打開檔案選擇，選好後交給回呼並清掉選擇', () => {
    const { doc, view } = makeImageView();
    const input = doc.byId.interruptImageInput;
    const received = [];
    let opened = 0;
    input.addEventListener('click', () => {
        opened++;
    });
    view.bindImages((files) => received.push(files));

    doc.byId.interruptImageBtn.click();
    assert.equal(opened, 1);

    const file = fakeFile('a.png', 10);
    input.files = [file];
    input.value = 'C:\\fakepath\\a.png';
    input.dispatch('change');

    assert.equal(received.length, 1);
    assert.equal(received[0][0], file);
    // 清掉選擇：之後再選同一張圖片，change 才會再次觸發
    assert.equal(input.value, '');

    // 取消選擇（沒有檔案）不回呼
    input.files = [];
    input.dispatch('change');
    assert.equal(received.length, 1);
});

test('糾正 DOM：在糾正輸入框貼上圖片由這裡接管，貼純文字則不攔截', () => {
    const { doc, view } = makeImageView();
    const received = [];
    view.bindImages((files) => received.push(...files));
    const file = fakeFile('p.png', 10);

    const textPaste = doc.byId.interruptInput.dispatch('paste', {
        clipboardData: { items: [{ kind: 'string', type: 'text/plain', getAsFile: () => null }] },
    });
    assert.equal(textPaste.defaultPrevented, false);
    assert.equal(textPaste.propagationStopped, false);
    assert.equal(received.length, 0);

    const imagePaste = doc.byId.interruptInput.dispatch('paste', {
        clipboardData: {
            items: [
                { kind: 'string', type: 'text/plain', getAsFile: () => null },
                { kind: 'file', type: 'image/png', getAsFile: () => file },
                {
                    kind: 'file',
                    type: 'application/pdf',
                    getAsFile: () => fakeFile('x.pdf', 1, 'application/pdf'),
                },
            ],
        },
    });
    assert.equal(imagePaste.defaultPrevented, true);
    // 頁面全域的貼上處理會把圖片加進回饋區：不讓事件冒泡過去
    assert.equal(imagePaste.propagationStopped, true);
    assert.equal(received.length, 1);
    assert.equal(received[0], file);
});

test('糾正 DOM：列表項有圖片時多一個張數標記，純文字糾正沒有', () => {
    const { doc, view } = makeImageView();

    view.renderItems(
        [
            { id: 'a', text: 'x', status: 'consumed', label: 'L', imageLabel: '含 2 張圖片' },
            { id: 'b', text: 'y', status: 'consumed', label: 'L', imageLabel: '' },
        ],
        () => {}
    );

    const [withImages, plain] = doc.byId.interruptList.children;
    assert.equal(withImages.children.length, 3); // 文字 + 張數 + 狀態
    assert.equal(withImages.children[1].className, 'interrupt-item-images');
    assert.equal(withImages.children[1].textContent, '含 2 張圖片');
    assert.equal(plain.children.length, 2);
});

test('糾正 DOM：模板沒有附圖元素時，視圖照常可用，附圖方法是空操作', () => {
    const { createInterruptView } = load('interrupt-manager.js');
    const doc = new FakeDocument(INTERRUPT_VIEW_IDS);
    const view = createInterruptView(doc);

    assert.doesNotThrow(() => {
        view.setImagesEnabled(true);
        view.renderImages([{ name: 'a.png', size: 1, type: 'image/png', data: 'QQ==' }], () => {});
        view.bindImages(() => {});
    });
    assert.equal(doc.byId.interruptInput.listeners.paste, undefined);
});

// ---------------------------------------------------------------- 糾正附圖（app.js 接線）

/**
 * 載入真正的 interrupt-manager.js 與 app.js，用 Object.create 繞過建構函式，只跑
 * initializeInterruptManager：驗證圖片大小限制的來源，以及選圖 / 貼上 / 發送的接線
 */
function makeInterruptApp({ imageHandler, settings = {}, withImageUi = true } = {}) {
    const doc = new FakeDocument(
        withImageUi ? [...INTERRUPT_VIEW_IDS, ...INTERRUPT_IMAGE_IDS] : INTERRUPT_VIEW_IDS
    );
    const timers = new FakeTimers();
    const sandbox = {
        console: { log() {}, warn() {}, error() {} },
        document: doc,
        setInterval: timers.setInterval,
        clearInterval: timers.clearInterval,
        setTimeout: timers.setTimeout,
        clearTimeout: timers.clearTimeout,
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    for (const file of ['interrupt-manager.js', '../app.js']) {
        const filename = path.join(MODULES, file);
        vm.runInContext(fs.readFileSync(filename, 'utf8'), sandbox, { filename });
    }
    const shown = [];
    sandbox.MCPFeedback.Utils = {
        safeQuerySelector: (selector) => doc.getElementById(selector.replace(/^#/, '')),
        showMessage: (text, type) => shown.push([text, type]),
    };

    const sent = [];
    const app = Object.create(sandbox.MCPFeedback.FeedbackApp.prototype);
    app.webSocketManager = {
        send: (message) => {
            sent.push(message);
            return true;
        },
        requestSessionStatus() {},
    };
    app.settingsManager = { get: (key) => settings[key] };
    app.imageHandler = imageHandler;
    app.initializeInterruptManager();
    // 測試沙箱裡沒有 FileReader：換成假的讀取
    app.interruptManager.readFile = (file) => Promise.resolve(`B64:${file.name}`);

    return { app, doc, sent, shown };
}

// 讓已排隊的 Promise 回呼先跑完
const flushPromises = () => new Promise((resolve) => setImmediate(resolve));

test('糾正附圖（app.js 接線）：選圖後發送，訊息帶圖片，回執後清空輸入框與圖片', async () => {
    const { app, doc, sent } = makeInterruptApp();
    app.interruptManager.syncFromStatus(IMAGE_STATUS);
    doc.byId.interruptInput.value = '看這張截圖';

    doc.byId.interruptImageInput.files = [fakeFile('a.png', 1000)];
    doc.byId.interruptImageInput.dispatch('change');
    await flushPromises();
    assert.equal(doc.byId.interruptImages.children.length, 1);

    doc.byId.interruptSendBtn.click();

    same(sent, [
        {
            type: 'submit_interrupt',
            text: '看這張截圖',
            images: [{ name: 'a.png', size: 1000, type: 'image/png', data: 'B64:a.png' }],
        },
    ]);

    app.interruptManager.handleMessage({
        type: 'interrupt_posted',
        item: { id: 'a', text: '看這張截圖', status: 'pending', image_count: 1 },
        interrupts: [{ id: 'a', text: '看這張截圖', status: 'pending', image_count: 1 }],
    });

    assert.equal(doc.byId.interruptInput.value, '');
    assert.equal(doc.byId.interruptImages.children.length, 0);
});

test('糾正附圖（app.js 接線）：圖片大小限制取自圖片處理器，沒有處理器時取設定值', async () => {
    const tryAdd = async (options, size) => {
        const ctx = makeInterruptApp(options);
        ctx.app.interruptManager.syncFromStatus(IMAGE_STATUS);
        await ctx.app.interruptManager.addFiles([fakeFile('x.png', size)]);
        return ctx;
    };

    // 圖片處理器的限制優先（回饋提交時用的就是它）
    let ctx = await tryAdd({ imageHandler: { imageSizeLimit: MB }, settings: { imageSizeLimit: 0 } }, 2 * MB);
    assert.equal(ctx.app.interruptManager.images.length, 0);
    assert.equal(ctx.shown.length, 1);

    // 沒有圖片處理器：用設定值
    ctx = await tryAdd({ settings: { imageSizeLimit: MB } }, 2 * MB);
    assert.equal(ctx.app.interruptManager.images.length, 0);
    assert.equal(ctx.shown.length, 1);

    // 沒有限制（0）或值不是數字：只受糾正自己的 5 MB 上限約束
    ctx = await tryAdd({ settings: { imageSizeLimit: 0 } }, 2 * MB);
    assert.equal(ctx.app.interruptManager.images.length, 1);
    ctx = await tryAdd({ settings: { imageSizeLimit: 'abc' } }, 2 * MB);
    assert.equal(ctx.app.interruptManager.images.length, 1);
    ctx = await tryAdd({}, 6 * MB);
    assert.equal(ctx.app.interruptManager.images.length, 0);
});

test('糾正附圖（app.js 接線）：在糾正輸入框貼上圖片會加到糾正，不冒泡到回饋區', async () => {
    const { app, doc } = makeInterruptApp();
    app.interruptManager.syncFromStatus(IMAGE_STATUS);

    const event = doc.byId.interruptInput.dispatch('paste', {
        clipboardData: {
            items: [{ kind: 'file', type: 'image/png', getAsFile: () => fakeFile('p.png', 500) }],
        },
    });
    await flushPromises();

    assert.equal(event.propagationStopped, true);
    assert.equal(app.interruptManager.images.length, 1);
});

test('糾正附圖（app.js 接線）：模板沒有附圖元素時，糾正仍可正常發送文字', () => {
    const { app, doc, sent } = makeInterruptApp({ withImageUi: false });
    app.interruptManager.syncFromStatus(IMAGE_STATUS);
    doc.byId.interruptInput.value = '只有文字';

    doc.byId.interruptSendBtn.click();

    same(sent, [{ type: 'submit_interrupt', text: '只有文字' }]);
});

// ---------------------------------------------------------------- 糾正附圖（翻譯）

test('糾正附圖：三種語言都有附圖相關的翻譯，佔位符與程式傳入的一致', () => {
    const locales = path.resolve(__dirname, '../../src/mcp_feedback_enhanced/web/locales');
    // 翻譯 key -> 程式會傳入的佔位符
    const expected = {
        'interrupt.addImage': [],
        'interrupt.imageRemove': [],
        'interrupt.imageCount': ['{count}'],
        'interrupt.imageOnly': [],
        'interrupt.imageTypeUnsupported': ['{filename}'],
        'interrupt.imageLimit': ['{max}'],
        'interrupt.imageTotalTooLarge': ['{limit}'],
        'interrupt.imageUnsupported': [],
        'interrupt.badImage': [],
        'interrupt.tooManyImages': [],
        'interrupt.imageTooLarge': [],
        // 沿用回饋圖片上傳已有的翻譯
        'fileUpload.fileSizeExceeded': ['{filename}', '{limit}'],
        'fileUpload.processingFailed': [],
    };

    for (const name of ['zh-TW', 'zh-CN', 'en']) {
        const file = path.join(locales, name, 'translation.json');
        const translation = JSON.parse(fs.readFileSync(file, 'utf8'));
        for (const [key, placeholders] of Object.entries(expected)) {
            const [section, field] = key.split('.');
            const text = translation[section][field];
            assert.equal(typeof text, 'string', `${name}: ${key} 缺少翻譯`);
            assert.ok(text.length > 0, `${name}: ${key} 是空的`);
            const found = (text.match(/\{\w+\}/g) || []).sort();
            assert.deepEqual(found, [...placeholders].sort(), `${name}: ${key} 的佔位符`);
        }
    }
});

test('糾正待機：三種語言都有待機提示的翻譯，已不再使用的「草稿已清除」提示被移除', () => {
    const locales = path.resolve(__dirname, '../../src/mcp_feedback_enhanced/web/locales');

    for (const name of ['zh-TW', 'zh-CN', 'en']) {
        const file = path.join(locales, name, 'translation.json');
        const translation = JSON.parse(fs.readFileSync(file, 'utf8'));
        const idle = translation.interrupt.hintIdle;
        assert.equal(typeof idle, 'string', `${name}: interrupt.hintIdle 缺少翻譯`);
        assert.ok(idle.length > 0, `${name}: interrupt.hintIdle 是空的`);
        assert.deepEqual(idle.match(/\{\w+\}/g) || [], [], `${name}: interrupt.hintIdle 不該有佔位符`);
        assert.equal(translation.interrupt.draftDiscarded, undefined, `${name}: draftDiscarded 應已移除`);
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
    return { app, ui, calls, constants, sandbox };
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

function makeGuardedSubmit(options = {}) {
    const env = makeSubmitApp(options);
    const { app, sandbox, calls } = env;
    const text = { value: 'A draft', focus() {} };
    const cache = new Map();
    sandbox.sessionStorage = {
        getItem: key => cache.get(key) || null,
        setItem: (key, value) => cache.set(key, value),
        removeItem: key => cache.delete(key),
    };
    sandbox.MCPFeedback.Utils.safeQuerySelector = selector => selector === '#combinedFeedbackText' ? text : null;
    app.currentSessionId = 'A';
    app.currentProject = 'project';
    app.interruptManager.syncFromStatus = () => {};
    app.interruptManager.reset = () => {};
    app.webSocketManager.isReady = () => true;
    app.imageHandler.getImages = () => [];
    app.imageHandler.restoreImages = images => { calls.restored = images; };
    app.webSocketManager.requestSessionStatus = () => {};
    app.recordUserMessage = message => { calls.recorded = (calls.recorded || []).concat(message); };
    app.refreshSessionList = () => {};
    app.refreshPageContent = () => {};
    app.checkAndStartAutoSubmit = () => {};
    sandbox.setTimeout = fn => fn();
    sandbox.document = { title: '' };
    return { ...env, text, cache };
}

test('交付保护：连接打开先等会话核对，同轮次只补发一次', () => {
    const { app, calls } = makeGuardedSubmit();
    app.webSocketManager.isReady = () => false;
    app.submitFeedback();
    app.handleWebSocketOpen();
    assert.equal(calls.sent.length, 0);
    app.webSocketManager.isReady = () => true;
    const status = { session_id: 'A', status: 'waiting', project_directory: 'project' };
    app._originalHandleStatusUpdate(status);
    app._originalHandleStatusUpdate(status);
    assert.equal(calls.sent.length, 1);
    assert.equal(calls.sent[0].session_id, 'A');
});

test('交付保护：重连时已换会话，不把上一轮草稿自动交给新问题', () => {
    const { app, calls, text } = makeGuardedSubmit();
    app.webSocketManager.isReady = () => false;
    app.submitFeedback();
    app.handleWebSocketOpen();
    app.webSocketManager.isReady = () => true;
    app._originalHandleStatusUpdate({ session_id: 'B', status: 'waiting', project_directory: 'project' });
    assert.equal(calls.sent.length, 0);
    assert.equal(app.pendingSubmission, null);
    assert.equal(text.value, 'A draft');
    app.submitFeedback();
    assert.equal(calls.sent[0].session_id, 'B');
});

test('交付保护：发送失败与重试前不记历史，确认只记一次', () => {
    const { app, calls } = makeGuardedSubmit({ sendOk: false });
    app.submitFeedback();
    assert.equal(calls.recorded, undefined);
    app.webSocketManager.send = () => true;
    app.submitFeedback();
    assert.equal(calls.recorded, undefined);
    app.handleFeedbackReceived({ session_id: 'A' });
    app.handleFeedbackReceived({ session_id: 'A' });
    assert.equal(calls.recorded.length, 1);
});

test('交付保护：同一页刷新恢复图文，切换会话不读取别的会话缓存', () => {
    const { app, text, calls, cache } = makeGuardedSubmit();
    const images = [{ name: 'snapshot.png', data: 'YQ==', type: 'image/png', size: 1 }];
    app.imageHandler.getImages = () => images;
    app.saveDraft();
    text.value = '';
    app.imageHandler.getImages = () => [];
    app.currentSessionId = 'B';
    app.restoreSavedDraft();
    assert.equal(text.value, '');
    app.currentSessionId = 'A';
    app.restoreSavedDraft();
    assert.equal(text.value, 'A draft');
    same(calls.restored, images);
    app.handleFeedbackReceived({ session_id: 'A' });
    assert.equal(cache.size, 0);
});

test('交付保护：已领取状态不被迟到的提交确认覆盖，服务器记录时前端不重复写入', () => {
    const { app, calls, sandbox } = makeGuardedSubmit();
    const button = { setAttribute(key, value) { this[key] = value; } };
    const originalSelector = sandbox.MCPFeedback.Utils.safeQuerySelector;
    sandbox.MCPFeedback.Utils.safeQuerySelector = sel => sel === '#submitBtn' ? button : originalSelector(sel);
    vm.runInContext(fs.readFileSync(path.join(MODULES, 'ui-manager.js'), 'utf8'), sandbox);
    const ui = Object.create(sandbox.MCPFeedback.UIManager.prototype);
    ui.updateStatusIndicator = () => {};
    ui.feedbackState = WAITING;
    app.uiManager = ui;
    app.sessionManager = { dataManager: {
        isUserMessageRecordingEnabled: () => true,
        getUserMessagePrivacyLevel: () => 'basic',
        loadFromServer() {},
    } };
    app.serverCapabilities = { feedback_history: true };
    app.submitFeedback();
    assert.equal(calls.sent[0].recording, 'basic');
    assert.equal(button.disabled, true);
    assert.equal(button['data-i18n'], 'buttons.processing');
    const status = { session_id: 'A', status: 'feedback_submitted' };
    app._originalHandleStatusUpdate({ ...status, feedback_delivered: false });
    assert.equal(button['data-i18n'], 'feedback.awaitingPickup');
    app._originalHandleStatusUpdate({ ...status, feedback_delivered: true });
    app.handleFeedbackReceived({ session_id: 'A', feedback_delivered: false });
    assert.equal(button['data-i18n'], 'feedback.pickedUp');
    assert.equal(calls.recorded, undefined);
});

test('交付保护：图片校验失败保留草稿，允许再次提交', () => {
    const { app, calls, text, ui } = makeGuardedSubmit();
    app.submitFeedback();
    app.handleWebSocketMessage({ type: 'notification', code: 'feedback.invalidImages', session_id: 'A' });
    assert.equal(text.value, 'A draft');
    assert.equal(ui.state, WAITING);
    assert.equal(app.uiManager.submitFailed, true);
    assert.equal(calls.recorded, undefined);
    app.submitFeedback();
    assert.equal(calls.sent.length, 2);
    assert.equal(app.uiManager.submitFailed, false);
});

test('交付保护：页面刷新后撤回可从服务端还原原图', () => {
    const { manager, calls } = makePending();
    const images = [{ type: 'image/png', name: 'screen.png', data: 'eA==', size: 1 }];
    manager.enter({ window: 5, remaining: 2 });
    manager.onRetracted({ feedback: '图文', images });
    same(calls.restored, [{ feedback: '图文', images }]);
    assert.equal(calls.recorded.length, 0);
});

test('交付保护：离线提交后修改草稿取消补发，禁用存储也能手动提交', () => {
    const { app, calls, sandbox, text } = makeGuardedSubmit();
    sandbox.clearTimeout = () => {};
    Object.defineProperty(sandbox, 'sessionStorage', { get() { throw new Error('disabled'); } });
    app.webSocketManager.isReady = () => false;
    app.submitFeedback();
    text.value = 'draft changed';
    app.onDraftInput();
    app.handleWebSocketOpen();
    app.webSocketManager.isReady = () => true;
    app._originalHandleStatusUpdate({ session_id: 'A', status: 'waiting' });
    assert.equal(calls.sent.length, 0);
    app.submitFeedback();
    assert.equal(calls.sent[0].feedback, 'draft changed');
});

test('交付保护：历史加载期间切换项目，不混写旧数据', async () => {
    const { sandbox } = makeGuardedSubmit();
    for (const name of ['utils/status-utils.js', 'session/session-data-manager.js']) {
        vm.runInContext(fs.readFileSync(path.join(MODULES, name), 'utf8'), sandbox);
    }
    const data = Object.create(sandbox.MCPFeedback.Session.DataManager.prototype);
    data.loadSequence = 0;
    data.historyProject = 'p1';
    data.sessionHistory = [{ session_id: 'A' }];
    data.sessionStats = {};
    data.saveQueue = Promise.resolve();
    const writes = [];
    let archiveProject = 'p1';
    sandbox.fetch = async (url, options) => {
        if (options) {
            writes.push(JSON.parse(options.body));
            return { ok: true };
        }
        const live = url.includes('all-sessions');
        return { ok: true, json: async () => ({
            project_key: live ? 'p2' : archiveProject,
            session_id: 'B',
            sessions: live ? [{ session_id: 'B', is_current: true, status: 'waiting' }] : [],
        }) };
    };
    await data.loadFromServer();
    await data.saveQueue;
    assert.equal(writes.length, 0);
    archiveProject = 'p2';
    await data.loadFromServer();
    await data.saveQueue;
    assert.equal(writes.length, 1);
    assert.equal(writes[0].session_id, 'B');
    assert.deepEqual(writes[0].sessions.map(item => item.session_id), ['B']);
});
