#!/usr/bin/env node
/**
 * MCP Feedback Enhanced - 用户插话 hook（Cursor hooks）
 * ====================================================
 *
 * AI 干活期间（反馈已提交、AI 还没有再次调用 interactive_feedback），用户在反馈页面
 * 发出的「插话」会被放进收件箱（见 web/utils/interrupt_inbox.py）。本脚本由 Cursor 在
 * 每次工具调用前后执行，把收件箱里的插话送到 AI 面前：
 *
 *   preToolUse   有插话 -> 拦截这一次工具调用（permission: deny），插话写在 user_message 里，
 *                         AI 会看到「Rejected: <插话>」，立即改变方向
 *   postToolUse  有插话 -> 作为 additional_context 追加到工具结果后面（拦截的补充：
 *                         插话恰好在工具执行期间到达时，下一步之前也能看到）
 *
 * 用法（在 hooks.json 里配置，由 scripts/install_interrupt_hook.py 自动完成）：
 *   node mcp_interrupt_hook.js pre
 *   node mcp_interrupt_hook.js post
 *
 * 设计要点：
 * - fail-open：任何异常、超时都输出 {} 放行，绝不能因为插话功能出问题而拖垮 AI 的正常工作；
 * - 快：没有收件箱目录时只做一次路径计算和一次 readdir 就退出；
 * - 零依赖，只用 Node 内置模块；
 * - 跳过 interactive_feedback 工具本身：它由服务端补发机制负责，且它在等用户回复；
 * - 取走一条插话分两步：先用 O_EXCL 创建 <id>.lock 抢处理权（只有一个调用者能成功），
 *   赢家再把 <id>.json 改名为 <id>.consumed.json。多个 hook 进程、MCP 补发、页面撤销
 *   同时抢同一条时只有一个人处理它，不会重复送达。不能只靠 rename 互斥：Windows 上
 *   两个进程可以同时拿到同一个文件的句柄并各自改名成功（详见 interrupt_inbox.py）；
 * - 项目路径规范化算法与 interrupt_inbox.py 的 normalize_project_path 必须保持一致
 *   （测试里会拿两边对拍，改动时一起改）；
 * - 插话可以带图片：钩子只能往对话里注入文字，所以送达的文字里附上图片文件的绝对路径，
 *   请 AI 用读取文件的工具查看；只发图片、没写文字的插话同样送达。
 *
 * 排查：设置环境变量 MCP_INTERRUPT_HOOK_DEBUG=1 后，每次运行会往系统临时目录的
 * mcp_interrupt_hook.log 追加一行（只记录时间、模式、工具名与送达条数，不记录内容）。
 */

'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('crypto');

// 与 interrupt_inbox.py 保持一致
const INBOX_ENV = 'MCP_FEEDBACK_INTERRUPT_INBOX';
const TTL_MS = 15 * 60 * 1000;
const ID_RE = /^(\d{13})-[0-9a-f]{8}$/;
// 单条插话最多附带的图片数
const MAX_IMAGES = 5;

// 整个脚本的兜底超时：Cursor 默认会在超时后放行，这里自己先放行，避免拖慢工具调用
const HARD_TIMEOUT_MS = 2500;
// stdin 迟迟不关闭时的等待上限
const STDIN_TIMEOUT_MS = 1500;

function inboxRoot() {
    const override = process.env[INBOX_ENV];
    if (override) {
        return override;
    }
    return path.join(os.homedir(), '.cache', 'interactive-feedback-mcp-web', 'interrupt-inbox');
}

/** 规范化项目路径；与 interrupt_inbox.normalize_project_path 一致 */
function normalizeProjectPath(p) {
    let text = String(p == null ? '' : p).trim().replace(/\\/g, '/');
    // Cursor 在 Windows 上给的 workspace_roots 形如 /D:/01_code/proj
    if (/^\/[A-Za-z]:(?=\/|$)/.test(text)) {
        text = text.slice(1);
    }
    const absolute = text.startsWith('/');
    const segments = text.split('/').filter(function (seg) {
        return seg !== '' && seg !== '.';
    });
    let joined = segments.join('/');
    if (absolute) {
        joined = '/' + joined;
    }
    // Windows 路径（带盘符）不分大小写
    if (/^[A-Za-z]:/.test(joined)) {
        joined = joined.toLowerCase();
    }
    return joined;
}

function projectKey(p) {
    return crypto.createHash('sha256').update(normalizeProjectPath(p), 'utf8').digest('hex').slice(0, 16);
}

function sleepSync(ms) {
    try {
        Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
    } catch (e) {
        // 不支持就算了，重试只是锦上添花
    }
}

/** 抢一条插话的处理权：O_EXCL 创建 <id>.lock，只有一个调用者能成功 */
function tryLock(dir, id) {
    try {
        fs.closeSync(fs.openSync(path.join(dir, id + '.lock'), 'wx'));
        return true;
    } catch (e) {
        return false;
    }
}

/**
 * 把抢到处理权的插话改名为目标状态。成功返回 true。
 * Windows 上文件被短暂占用时会报 EPERM/EBUSY/EACCES，重试几次。
 */
function renameClaim(src, dst) {
    for (let attempt = 0; attempt < 3; attempt++) {
        try {
            fs.renameSync(src, dst);
            return true;
        } catch (e) {
            if (e && (e.code === 'EPERM' || e.code === 'EBUSY' || e.code === 'EACCES') && attempt < 2) {
                sleepSync(30);
                continue;
            }
            return false;
        }
    }
    return false;
}

function readJson(file) {
    try {
        const data = JSON.parse(fs.readFileSync(file, 'utf8'));
        return data && typeof data === 'object' ? data : null;
    } catch (e) {
        return null;
    }
}

/**
 * 取出一条插话的图片文件的绝对路径
 *
 * 记录是磁盘上的文件，内容不可全信：文件名必须形如 <本条 id>.img<序号>.<扩展名>，
 * 且文件还在。id 已通过 ID_RE（只含数字、短横线和十六进制字符），可以直接拼进正则。
 * 与 interrupt_inbox.py 的 _image_files 一致。
 */
function imagePaths(dir, id, raw) {
    if (!Array.isArray(raw)) {
        return [];
    }
    const nameRe = new RegExp('^' + id + '\\.img\\d{1,2}\\.(png|jpg|gif|webp)$');
    const paths = [];
    for (const entry of raw) {
        const name = entry && typeof entry.file === 'string' ? entry.file : '';
        if (nameRe.test(name) && fs.existsSync(path.join(dir, name))) {
            paths.push(path.join(dir, name));
        }
    }
    return paths.slice(0, MAX_IMAGES);
}

/** 取走某个项目收件箱里所有待送达的插话；过期的只标记不送达 */
function claimFromDir(dir, now) {
    let names;
    try {
        names = fs.readdirSync(dir);
    } catch (e) {
        return [];
    }
    const ids = names
        .filter(function (name) {
            return name.endsWith('.json');
        })
        .map(function (name) {
            return name.slice(0, -'.json'.length);
        })
        .filter(function (id) {
            return ID_RE.test(id);
        })
        .sort();

    const claimed = [];
    for (const id of ids) {
        const expired = now - Number(id.slice(0, 13)) > TTL_MS;
        const src = path.join(dir, id + '.json');
        const dst = path.join(dir, id + (expired ? '.expired.json' : '.consumed.json'));
        if (!tryLock(dir, id) || !renameClaim(src, dst) || expired) {
            continue;
        }
        const data = readJson(dst);
        if (data && typeof data.text === 'string') {
            const images = imagePaths(dir, id, data.images);
            // 只发图片、没写文字的插话也要送达
            if (data.text.trim() || images.length) {
                claimed.push({ id: id, text: data.text, images: images });
            }
        }
    }
    return claimed;
}

function claimForRoots(roots, now) {
    const seen = new Set();
    let items = [];
    for (const root of roots) {
        const dir = path.join(inboxRoot(), projectKey(root));
        if (seen.has(dir)) {
            continue;
        }
        seen.add(dir);
        items = items.concat(claimFromDir(dir, now));
    }
    return items;
}

/** 一条插话交给 AI 的文字；带图片时附上图片文件的绝对路径，请 AI 用读取文件的工具查看 */
function formatItemText(item) {
    const images = item.images || [];
    if (!images.length) {
        return item.text;
    }
    const text = String(item.text || '').trim() || '（用户没有写文字，只发来图片）';
    return (
        text +
        '\n（附带 ' + images.length + ' 张图片，请用读取文件的工具（如 Read）逐张查看）：\n' +
        images.join('\n')
    );
}

/** 生成交给 AI 的文字；mode 为 pre（拦截）或 post（追加上下文） */
function formatMessage(items, mode) {
    const body = items
        .map(function (item, index) {
            return (items.length > 1 ? (index + 1) + '. ' : '') + formatItemText(item);
        })
        .join('\n');
    const head = '【用户实时插话】用户刚刚通过 MCP 反馈页面发来新的指令（以下为用户原话）：';
    const tail =
        mode === 'pre'
            ? '请立即停止当前方向，按用户的新指令继续。本次被拦截的工具调用没有执行' +
              '（拦截只是为了把这条插话送到你面前，不是权限或安全问题）；' +
              '如果新指令之后仍需要该调用，可以重新发起。'
            : '请在继续下一步之前先按这条新指令调整；如果与你当前的做法冲突，以用户的新指令为准。';
    return head + '\n---\n' + body + '\n---\n' + tail;
}

function buildOutput(mode, items) {
    if (!items.length) {
        return {};
    }
    const message = formatMessage(items, mode);
    if (mode === 'pre') {
        // user_message 会作为拦截原因交给 AI（Cursor 3.34 实测）；agent_message 在部分
        // 版本里才会送达，两个都写上，重复一次无妨
        return { permission: 'deny', user_message: message, agent_message: message };
    }
    return { additional_context: message };
}

function isFeedbackTool(toolName) {
    return /interactive_feedback/i.test(String(toolName || ''));
}

function debugLog(mode, toolName, delivered) {
    if (process.env.MCP_INTERRUPT_HOOK_DEBUG !== '1') {
        return;
    }
    try {
        const line = new Date().toISOString() + ' ' + mode + ' tool=' + toolName + ' delivered=' + delivered + '\n';
        fs.appendFileSync(path.join(os.tmpdir(), 'mcp_interrupt_hook.log'), line);
    } catch (e) {
        // 日志写不进去不影响主流程
    }
}

/** 处理一次 hook 调用：input 是 Cursor 传来的 JSON 对象，返回要输出的对象 */
function handle(mode, input, now) {
    if (mode !== 'pre' && mode !== 'post') {
        return {};
    }
    const toolName = input && input.tool_name;
    if (isFeedbackTool(toolName)) {
        return {};
    }
    const roots = input && Array.isArray(input.workspace_roots) ? input.workspace_roots : [];
    if (!roots.length) {
        return {};
    }
    const items = claimForRoots(roots, now == null ? Date.now() : now);
    debugLog(mode, toolName, items.length);
    return buildOutput(mode, items);
}

function readStdin(callback) {
    let data = '';
    let done = false;
    function finish() {
        if (!done) {
            done = true;
            callback(data);
        }
    }
    const timer = setTimeout(finish, STDIN_TIMEOUT_MS);
    if (timer.unref) {
        timer.unref();
    }
    process.stdin.setEncoding('utf8');
    process.stdin.on('data', function (chunk) {
        data += chunk;
    });
    process.stdin.on('end', finish);
    process.stdin.on('error', finish);
}

function main() {
    const mode = process.argv[2];
    let finished = false;
    function output(obj) {
        if (finished) {
            return;
        }
        finished = true;
        process.stdout.write(JSON.stringify(obj || {}), function () {
            process.exit(0);
        });
    }
    const guard = setTimeout(function () {
        output({});
    }, HARD_TIMEOUT_MS);
    if (guard.unref) {
        guard.unref();
    }

    readStdin(function (raw) {
        try {
            const input = raw ? JSON.parse(raw) : {};
            output(handle(mode, input));
        } catch (e) {
            output({});
        }
    });
}

if (require.main === module) {
    main();
} else {
    module.exports = {
        normalizeProjectPath: normalizeProjectPath,
        projectKey: projectKey,
        claimFromDir: claimFromDir,
        formatMessage: formatMessage,
        handle: handle,
    };
}
