// Shows builds, on the main page, on a daemon's page and on a build's page

const BUILD_STATUS = {
    running: ['Building', 'badge-busy'],
    succeeded: ['Succeeded', 'badge-idle'],
    failed: ['Failed', 'badge-failed'],
    timed_out: ['Timed out', 'badge-failed'],
    cancelled: ['Cancelled', 'badge-stopped'],
};

// Escape HTML to prevent XSS
function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text ?? '';
    return div.innerHTML;
}

function buildBadge(build) {
    const [label, badge] = BUILD_STATUS[build.status] || [build.status, ''];
    return `<span class="badge ${badge}">${escapeHtml(label)}</span>`;
}

function formatDuration(seconds) {
    if (seconds < 10) return `${seconds.toFixed(1)}s`;
    const total = Math.round(seconds);
    const [hours, minutes] = [Math.floor(total / 3600), Math.floor(total / 60) % 60];
    if (hours) return `${hours}h ${minutes}m`;
    return minutes ? `${minutes}m ${total % 60}s` : `${total}s`;
}

// A finished build's duration, or the time a running one has taken so far
function buildDuration(build) {
    if (build.duration !== null) return formatDuration(build.duration);
    const seconds = Math.max(0, (Date.now() - new Date(build.start_time)) / 1000);
    return `<span data-running-since="${escapeHtml(build.start_time)}">${formatDuration(Math.floor(seconds))}</span>`;
}

setInterval(() => {
    for (const element of document.querySelectorAll('[data-running-since]')) {
        const seconds = (Date.now() - new Date(element.dataset.runningSince)) / 1000;
        element.textContent = formatDuration(Math.max(0, Math.floor(seconds)));
    }
}, 1000);

// Time of day, with the date if it isn't today
function formatBuildStart(isoString) {
    const date = new Date(isoString);
    const today = date.toDateString() === new Date().toDateString();
    return today ? date.toLocaleTimeString() : date.toLocaleString();
}

function buildUrl(build) {
    return `/builds/${encodeURIComponent(build.id)}`;
}

function daemonLink(build) {
    if (!build.daemon_pid) return '—';
    const pid = escapeHtml(build.daemon_pid);
    return `<a class="link" href="/daemon/${pid}">${pid}</a>`;
}

function countBuilds(builds) {
    const running = builds.filter(build => build.status === 'running').length;
    return `${running} running, ${builds.length - running} finished`;
}

// Table of builds, the running ones first
function renderBuildsTable(builds, { showDaemon }) {
    const isRunning = build => build.status === 'running';
    const sorted = [...builds.filter(isRunning), ...builds.filter(build => !isRunning(build))];
    return `
        <div class="builds-table">
            <table>
                <thead>
                    <tr>
                        <th>Task</th>
                        <th>Result</th>
                        <th>Started</th>
                        <th>Duration</th>
                        ${showDaemon ? '<th>Daemon</th>' : ''}
                        <th>Output</th>
                    </tr>
                </thead>
                <tbody>
                    ${sorted.map(build => `
                        <tr>
                            <td class="build-task"><code>${escapeHtml(build.task)}</code></td>
                            <td>${buildBadge(build)}</td>
                            <td class="text-small nowrap">${formatBuildStart(build.start_time)}</td>
                            <td class="text-small nowrap">${buildDuration(build)}</td>
                            ${showDaemon ? `<td>${daemonLink(build)}</td>` : ''}
                            <td>
                                <a class="btn btn-secondary btn-sm" href="${buildUrl(build)}">
                                    <span class="icon icon-logs"></span> Output
                                </a>
                            </td>
                        </tr>
                    `).join('')}
                </tbody>
            </table>
        </div>
    `;
}
