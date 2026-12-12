const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, 'templates/index.html'), 'utf8');
const source = html.match(/<script>([\s\S]+?)<\/script>/)[1];

function dashboard() {
    const nodes = new Map();
    const timers = new Set();
    function node(id) {
        if (!nodes.has(id)) {
            nodes.set(id, { style: {}, classList: { add() {}, remove() {} }, addEventListener() {} });
        }
        return nodes.get(id);
    }
    const context = vm.createContext({
        document: { getElementById: node, addEventListener() {} },
        window: {},
        setTimeout(callback) { timers.add(callback); return callback; },
        clearTimeout(callback) { timers.delete(callback); },
        alert(message) { assert.fail(message); },
    });
    vm.runInContext(source, context);
    return { context, timers, node };
}

const response = data => ({ ok: true, json: async () => data });
const ended = (status, result) => ({ queue: [{ channel: '<demo>', status, result }] });

test('stale status cannot overwrite a failure or restart a finished poll', async () => {
    const { context, timers, node } = dashboard();
    let resolve;
    context.fetch = () => new Promise(done => { resolve = done; });
    const slow = context.updateProgress();
    context.fetch = async () => response(ended('error', { error: 'Could not save' }));
    await context.updateProgress();
    resolve(response({ active: true, queue: [] }));
    await slow;
    assert.equal(timers.size, 0);
    assert.equal(node('resultText').textContent, 'Could not save');
    assert.match(node('queueList').innerHTML, /&lt;demo&gt;/);
    assert.equal(node('progressContainer').style.display, 'none');
});

test('one live poll, no permanent timer or missing result after a rate limit', async () => {
    const { context, timers, node } = dashboard();
    for (const status of ['queued', 'running']) {
        context.fetch = async () => response(ended(status, null));
        await context.updateProgress();
        assert.equal(timers.size, 1);
    }
    for (const [status, result, title] of [
        ['error', { rate_limited: true }, 'Rate limit reached'],
        ['stopped', { stopped: true }, 'Extraction stopped'],
        ['completed', { channel_name: 'Sample', total_videos: 1, total_comments: 8 }, 'Extraction complete'],
    ]) {
        context.fetch = async () => response(ended(status, result));
        await context.updateProgress();
        assert.equal(timers.size, 0);
        assert.equal(node('resultTitle').textContent, title);
        assert.equal(node('resultBox').innerHTML, undefined);
    }
    assert.match(node('resultText').textContent, /8 comments/);
});

test('the dashboard requests compact summaries and can render without Plotly', async () => {
    const { context, node } = dashboard();
    const calls = [];
    context.fetch = async url => {
        calls.push(url);
        return response({
            channel_name: 'Sample', total_replies: 1,
            videos: [{ video_id: 'demo', title: '<demo> "quoted"', comment_count: 7 }],
        });
    };
    await context.viewFileDetail('@Demo #1');
    assert.deepEqual(calls, ['/api/file-detail/%40Demo%20%231?summary=1']);
    assert.equal(node('detailReplies').textContent, '1');
    assert.match(node('videoList').innerHTML, /&lt;demo&gt; &quot;quoted&quot;/);
    assert.match(node('chartVideos').textContent, /Plotly/);
});
