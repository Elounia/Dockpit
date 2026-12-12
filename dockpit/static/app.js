function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[ch]));
}
function capitalize(str) {
    if (!str || typeof str !== 'string') return '';
    const s = str.trim().replace(/^\/+/, '');
    if (!s) return '';
    return s.charAt(0).toUpperCase() + s.slice(1);
}
function escapedView(value) {
    if (typeof value === 'string') return escapeHtml(value);
    if (Array.isArray(value)) return value.map(escapedView);
    if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, escapedView(item)]));
    return value;
}
function loadPreferences() {
    try { return JSON.parse(localStorage.getItem('dockpit.preferences') || '{}') || {}; }
    catch { return {}; }
}
function savePreferences() {
    try { localStorage.setItem('dockpit.preferences', JSON.stringify({
        expanded: [...expandedStacks], filter: activeQuickFilter,
        sort: document.getElementById('sortBy').value,
        search: document.getElementById('searchInput').value,
        stackAssignments: Object.fromEntries(stackAssignments),
    })); return true; } catch { return false; /* Storage can be disabled by the browser. */ }
}
const preferences = loadPreferences();
let latestData = null;
const stackAssignments = new Map(Object.entries(preferences.stackAssignments || {}).filter(([name, stack]) => typeof stack === 'string' && stack.trim() && stack.length <= 120).map(([name, stack]) => [name, capitalize(stack)]));
let modalGeneration = 0;
let modalPreviousFocus = null;
let autoRefresh = true;
let refreshInterval = null;
let expandedStacks = new Set(Array.isArray(preferences.expanded) ? preferences.expanded : []);
let activeQuickFilter = preferences.filter || 'all';

function copyText(text, btn) {
    if (!text) return;
    navigator.clipboard.writeText(text).then(() => {
        const orig = btn.innerHTML;
        btn.innerHTML = '<i class="fa-solid fa-check text-emerald-400"></i> Copied';
        btn.classList.add('border-emerald-500/50');
        setTimeout(() => {
            btn.innerHTML = orig;
            btn.classList.remove('border-emerald-500/50');
        }, 1800);
    }).catch(err => {
        console.error('Copy failed:', err);
    });
}

function getHealthBadge(health) {
    const h = (health || '').toLowerCase();
    if (h === 'healthy') {
        return { icon: 'fa-circle-check', color: 'text-emerald-400', bg: 'bg-emerald-500/15', border: 'border-emerald-500/30', label: 'Healthy' };
    }
    if (h === 'running') {
        return { icon: 'fa-circle-play', color: 'text-blue-400', bg: 'bg-blue-500/15', border: 'border-blue-500/30', label: 'Running' };
    }
    if (h === 'unhealthy') {
        return { icon: 'fa-triangle-exclamation', color: 'text-rose-400', bg: 'bg-rose-500/15', border: 'border-rose-500/30', label: 'Unhealthy' };
    }
    if (h === 'starting') {
        return { icon: 'fa-circle-notch fa-spin', color: 'text-amber-400', bg: 'bg-amber-500/15', border: 'border-amber-500/30', label: 'Starting' };
    }
    return { icon: 'fa-circle-stop', color: 'text-slate-400', bg: 'bg-slate-500/15', border: 'border-slate-500/30', label: health || 'Exited' };
}

function getStackIcon(name) {
    const n = name.toLowerCase();
    if (n.includes('database') || n.includes('mariadb') || n.includes('postgres') || n.includes('mysql') || n.includes('redis') || n.includes('mongo')) {
        return { icon: 'fa-database', color: 'text-cyan-400', bg: 'bg-cyan-500/15', border: 'border-cyan-500/30' };
    }
    if (n.includes('vpn') || n.includes('proxy') || n.includes('gateway') || n.includes('tunnel') || n.includes('security')) {
        return { icon: 'fa-shield-halved', color: 'text-rose-400', bg: 'bg-rose-500/15', border: 'border-rose-500/30' };
    }
    if (n.includes('ai') || n.includes('rag') || n.includes('llm') || n.includes('vector')) {
        return { icon: 'fa-brain', color: 'text-purple-400', bg: 'bg-purple-500/15', border: 'border-purple-500/30' };
    }
    if (n.includes('mail') || n.includes('stalwart')) {
        return { icon: 'fa-envelope', color: 'text-amber-400', bg: 'bg-amber-500/15', border: 'border-amber-500/30' };
    }
    if (n.includes('game') || n.includes('amp')) {
        return { icon: 'fa-gamepad', color: 'text-emerald-400', bg: 'bg-emerald-500/15', border: 'border-emerald-500/30' };
    }
    if (n.includes('portainer') || n.includes('admin') || n.includes('dockpit')) {
        return { icon: 'fa-sliders', color: 'text-indigo-400', bg: 'bg-indigo-500/15', border: 'border-indigo-500/30' };
    }
    return { icon: 'fa-cubes', color: 'text-indigo-400', bg: 'bg-indigo-500/15', border: 'border-indigo-500/30' };
}

let statsPending = false;
let statsAbort = null;
async function fetchStats(force = false) {
    if (statsPending || document.hidden || (!autoRefresh && !force)) return;
    statsPending = true;
    statsAbort = new AbortController();
    try {
        const res = await fetch('/api/stats', {signal: statsAbort.signal});
        if (!res.ok) throw new Error('API returned status ' + res.status);
        const data = await res.json();
        latestData = data;

        updateTopKPIs(dashboardData());
        renderDashboard();

        updateSystemIndicator(data);
        renderIssues(data);

    } catch (err) {
        if (err.name === 'AbortError') return;
        console.error('Error fetching stats:', err);
        updateSystemIndicator(latestData, true);
    } finally { statsPending = false; }
}

function formatDiskBytes(numBytes) {
    if (!numBytes || numBytes <= 0) return '0 B';
    const num = Number(numBytes);
    const tb = 1000 * 1000 * 1000 * 1000;
    const gb = 1000 * 1000 * 1000;
    const mb = 1000 * 1000;
    if (num >= tb) return `${(num / tb).toFixed(1)} TB`;
    if (num >= gb) return `${Math.round(num / gb)} GB`;
    if (num >= mb) return `${Math.round(num / mb)} MB`;
    return `${Math.round(num)} B`;
}

function formatMemBytes(numBytes) {
    if (!numBytes || numBytes <= 0 || !Number.isFinite(Number(numBytes))) return '0 B';
    const num = Number(numBytes);
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    const i = Math.min(units.length - 1, Math.floor(Math.log(num) / Math.log(1024)));
    return `${(num / Math.pow(1024, i)).toFixed(i > 1 ? 1 : 0).replace(/\.0$/, '')} ${units[i]}`;
}

function formatBytesNoDec(numBytes) {
    return formatMemBytes(numBytes);
}

function cleanGpuName(rawName) {
    if (!rawName) return '';
    return rawName.replace(/\s*\[.*?\]/g, '').trim() || rawName;
}

function formatImageName(img) {
    if (!img) return '—';
    if (img.startsWith('sha256:')) return img.slice(7, 19);
    if (/^[0-9a-f]{64}$/i.test(img)) return img.slice(0, 12);
    if (img.includes('@sha256:')) {
        const [repo, digest] = img.split('@sha256:');
        return `${repo}:${digest.slice(0, 12)}`;
    }
    return img;
}

function renderPortChips(portsStr) {
    if (!portsStr || !portsStr.trim()) {
        return '<span class="muted text-xs">No published ports</span>';
    }
    const parts = portsStr.split(',').map(s => s.trim()).filter(Boolean);
    const seen = new Set();
    const chips = [];
    for (const part of parts) {
        const match = part.match(/(?:(?:[0-9.]+|\[[0-9a-f:]+\]):)?(\d+)->(\d+(?:\/\w+)?)/i);
        if (match) {
            const hostPort = match[1];
            const containerPort = match[2];
            const key = `${hostPort}->${containerPort}`;
            if (seen.has(key)) continue;
            seen.add(key);
            const url = portUrl(hostPort);
            chips.push(`<a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer" class="port-chip" title="Open port ${hostPort}">${escapeHtml(hostPort)} &rarr; ${escapeHtml(containerPort)} <i class="fa-solid fa-arrow-up-right-from-square" style="font-size:9px"></i></a>`);
        } else {
            if (seen.has(part)) continue;
            seen.add(part);
            chips.push(`<span class="port-chip port-internal">${escapeHtml(part)}</span>`);
        }
    }
    return chips.length ? chips.join(' ') : '<span class="muted text-xs">No published ports</span>';
}

function findContainer(name) {
    if (!name) return null;
    const data = dashboardData();
    if (!data || !data.stacks) return null;
    const q = String(name).toLowerCase();
    for (const stack of Object.values(data.stacks)) {
        for (const c of stack.containers || []) {
            if (c.name === name || c.display_name === name || (c.name && c.name.toLowerCase() === q) || (c.display_name && c.display_name.toLowerCase() === q)) return c;
        }
    }
    return null;
}

function updateTopKPIs(data) {
    const sys = data.system || {}, gpu = sys.gpu || {}, devices = gpu.devices || [];
    const text = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.textContent = value;
    };
    const bar = (id, value) => {
        const el = document.getElementById(id);
        if (!el) return;
        el.style.width = `${Math.min(100, Math.max(0, value || 0))}%`;
        el.className = value >= 90 ? 'critical' : value >= 75 ? 'warning' : '';
    };
    const cpuMissing = sys.host_cpu_pct == null;
    text('sysCpu', cpuMissing ? 'Unavailable' : `${sys.host_cpu_pct.toFixed(1)}%`);
    const sysCpuEl = document.getElementById('sysCpu');
    if (sysCpuEl) sysCpuEl.classList.toggle('no-metrics', cpuMissing);
    text('sysCpuCores', `${sys.cpus || 1} cores · Docker ${(data.docker_host_cpu_perc || 0).toFixed(1)}%`);
    bar('sysCpuBar', sys.host_cpu_pct);
    text('sysRam', sys.mem_used_formatted || 'Unavailable');
    const sysRamEl = document.getElementById('sysRam');
    if (sysRamEl) sysRamEl.classList.toggle('no-metrics', !sys.mem_used_formatted || sys.mem_used_formatted === 'Unavailable');
    text('sysRamSub', `of ${sys.mem_total_formatted || '—'} · ${sys.mem_pct == null ? '—' : sys.mem_pct.toFixed(1)}%\nDocker ${data.docker_total_mem_str ?? 'Unavailable'}`);
    bar('sysRamBar', sys.mem_pct);

    const disk = sys.root_disk || {};
    const dataDisk = sys.data_disk;
    text('sysNvmeStats', disk.total_bytes == null ? 'Unavailable' : formatDiskBytes(disk.used_bytes));
    bar('sysNvmeBar', disk.pct);
    const dataWrap = document.getElementById('sysDataWrap');
    if (dataWrap) {
        if (dataDisk && dataDisk.total_bytes) {
            dataWrap.hidden = false;
            bar('sysDataBar', dataDisk.pct);
            const nvmeWrap = document.getElementById('sysNvmeWrap');
            if (nvmeWrap) nvmeWrap.title = `Root: ${formatDiskBytes(disk.used_bytes)} / ${formatDiskBytes(disk.total_bytes)} (${disk.pct ?? 0}%)`;
            dataWrap.title = `Data: ${formatDiskBytes(dataDisk.used_bytes)} / ${formatDiskBytes(dataDisk.total_bytes)} (${dataDisk.pct ?? 0}%)`;
            text('storageSub', `Root ${disk.pct ?? '—'}% · Data ${dataDisk.pct ?? '—'}% of ${formatDiskBytes(dataDisk.total_bytes)}`);
        } else {
            dataWrap.hidden = true;
            text('storageSub', `of ${formatDiskBytes(disk.total_bytes)} · ${disk.pct ?? '—'}% used`);
        }
    }

    const total = data.total_containers || 0, running = data.running_containers || 0;
    text('sysHealth', `${running} / ${total}`);
    text('sysUptime', `${data.total_stacks || 0} stacks · Up ${sys.uptime_str || '—'}`);
    text('count-all', total);
    bar('sysHealthBar', total ? running / total * 100 : 0);
    const healthBar = document.getElementById('sysHealthBar');
    if (healthBar) healthBar.className = '';

    const gpuNames = devices.map(d => cleanGpuName(d.name)).filter(Boolean).join(', ');
    const gpuMain = gpu.utilization_pct != null ? `${gpu.utilization_pct.toFixed(1)}%` : gpuNames || 'No GPU';
    text('sysGpu', gpuMain);
    const sysGpuEl = document.getElementById('sysGpu');
    if (sysGpuEl) {
        sysGpuEl.title = gpuNames || (gpu.utilization_pct != null ? `${gpu.utilization_pct.toFixed(1)}%` : 'No GPU');
        sysGpuEl.classList.toggle('no-metrics', gpu.utilization_pct == null);
    }
    const subText = gpu.utilization_pct != null ? gpuNames : devices.length ? 'No usage data' : 'No GPU detected';
    text('sysGpuName', subText);
    const sysGpuNameEl = document.getElementById('sysGpuName');
    if (sysGpuNameEl) sysGpuNameEl.title = subText;
    bar('sysGpuBar', gpu.utilization_pct);
}

function toggleStack(stackName) {
    if (expandedStacks.has(stackName)) {
        expandedStacks.delete(stackName);
    } else {
        expandedStacks.add(stackName);
    }
    renderDashboard();
    checkAutoResort();
}

function toggleExpandAll(expand) {
    if (!latestData || !latestData.stacks) return;
    if (expand) {
        Object.keys(dashboardData().stacks).forEach(s => expandedStacks.add(s));
    } else {
        expandedStacks.clear();
    }
    renderDashboard();
    checkAutoResort();
}

function setQuickFilter(type) {
    activeQuickFilter = ['all', 'running', 'stopped', 'issues', 'paused', 'starting', 'ports'].includes(type) ? type : 'all';
    document.querySelectorAll('.qf-btn').forEach(btn => btn.setAttribute('aria-pressed', btn.dataset.value === activeQuickFilter));
    const extra = document.querySelector(`.filter-popover [data-value="${activeQuickFilter}"]`);
    document.querySelector('.filters summary').textContent = extra ? extra.textContent : 'More filters';
    renderDashboard(true);
}

function toggleAutoRefresh() {
    autoRefresh = !autoRefresh;
    const btnText = document.getElementById('toggleText');
    const btnIcon = document.getElementById('toggleIcon');

    if (autoRefresh) {
        btnText.textContent = 'Pause';
        btnIcon.className = 'fa-solid fa-pause';
        startInterval();
        historyChart.start();
        fetchStats();
    } else {
        btnText.textContent = 'Start';
        btnIcon.className = 'fa-solid fa-play';
        clearInterval(refreshInterval);
        historyChart.stop();
    }
}

function startInterval() {
    clearInterval(refreshInterval);
    refreshInterval = setInterval(() => {
        if (autoRefresh) fetchStats();
    }, (latestData?.poll_interval || 2) * 1000);
}

// ==========================================
// TOP 4 CARDS INTERACTIVE MODALS
// ==========================================
function openGpuStatus(gpu) {
    const devices = gpu.devices || [];
    const number = (value, suffix) => value == null ? 'Not measured' : `${value.toFixed(1)}${suffix}`;
    const bytes = value => value == null ? 'Unavailable' : formatBytesNoDec(value);
    const content = devices.map(device => `<section class="gpu-device">
        <h4>${device.name}</h4><p class="muted">${device.vendor || ''}</p>
        <div class="diagnostic-facts">
            <div>GPU load: <span>${number(device.utilization_pct, '%')}</span></div>
            <div>${device.memory_kind === 'shared' ? 'Memory: <span>Shared system RAM</span>' : `VRAM: <span>${bytes(device.memory_used_bytes)} / ${bytes(device.memory_total_bytes)}</span>`}</div>
            ${device.frequency_mhz == null ? '' : `<div>Current clock: <span>${device.frequency_mhz.toFixed(0)} MHz</span></div>`}
            ${device.max_frequency_mhz == null ? '' : `<div>Configured max clock: <span>${device.max_frequency_mhz.toFixed(0)} MHz</span></div>`}
            ${device.temperature_c == null ? '' : `<div>Temperature: <span>${number(device.temperature_c, ' °C')}</span></div>`}
            ${device.power_w == null ? '' : `<div>Power: <span>${number(device.power_w, ' W')}</span></div>`}
        </div>
        ${device.utilization_note ? `<p class="muted">${device.utilization_note}</p>` : ''}
        ${device.memory_note ? `<p class="muted">${device.memory_note}</p>` : ''}
    </section>`).join('') || '<p class="muted">No GPU detected.</p>';
    openModal('GPU', 'Device measurements', content, '', () => fetchStats(true).then(() => openTopCardModal('gpu')));
}

function openTopCardModal(type) {
    if (!latestData) return;
    const sys = escapedView(latestData.system || {});
    const details = sys.details || {};

    if (type === 'cpu') {
        renderCpuDetailsModal(sys, details.cpu || {});
    } else if (type === 'gpu') {
        openGpuStatus(sys.gpu || {});
    } else if (type === 'memory') {
        renderMemoryDetailsModal(sys, details.memory || {});
    } else if (type === 'storage') {
        renderStorageDetailsModal(sys, details.storage || {});
    } else if (type === 'system') {
        renderSystemDetailsModal(sys, details.docker || {});
    }
}

function gpuPercent(value) {
    return value == null ? 'Unavailable' : `${value.toFixed(1)}%`;
}
function gpuBytes(value) {
    return value == null ? 'Unavailable' : formatBytesNoDec(value);
}
function renderGpuDetailsModal(gpu) {
    const devices = gpu.devices || [];
    const content = devices.map(d => `
        <div class="bg-slate-950 p-3.5 rounded-xl border border-slate-800 space-y-2">
            <h4 class="text-white font-bold">${d.name}</h4>
            <div class="text-xs text-slate-400 font-mono">${d.vendor} · ${d.id}</div>
            <div class="grid grid-cols-2 gap-3 text-sm text-slate-300">
                <div>GPU load: <strong>${d.utilization_pct == null ? 'Not measured' : gpuPercent(d.utilization_pct)}</strong></div>
                <div>${d.memory_kind === 'shared' ? 'Memory: <strong>Shared system RAM</strong>' : `VRAM: <strong>${gpuBytes(d.memory_used_bytes)} / ${gpuBytes(d.memory_total_bytes)}</strong>`}</div>
                ${d.frequency_mhz == null ? '' : `<div>Current clock: <strong>${d.frequency_mhz.toFixed(0)} MHz</strong></div>`}
                ${d.max_frequency_mhz == null ? '' : `<div>Configured max clock: <strong>${d.max_frequency_mhz.toFixed(0)} MHz</strong></div>`}
                ${d.temperature_c == null ? '' : `<div>Temperature: <strong>${d.temperature_c.toFixed(1)} °C</strong></div>`}
                ${d.power_w == null ? '' : `<div>Power: <strong>${d.power_w.toFixed(1)} W</strong></div>`}
            </div>
            ${d.utilization_pct == null && d.utilization_note ? `<p class="text-xs text-amber-300">${d.utilization_note}</p>` : ''}
            ${d.memory_note ? `<p class="text-xs text-slate-400">${d.memory_note}</p>` : ''}
        </div>`).join('') || '<p class="text-slate-400">No GPU detected. GPU measurements are unavailable.</p>';
    const measured = devices.length && devices.every(d => d.utilization_pct != null);
    openModal('Host GPU & memory', `${devices.length} graphics device(s) · ${measured ? 'utilization averaged across GPUs' : 'load measurements incomplete'}`,
        content + '<p class="text-xs text-slate-400">Temperature and power appear when exposed by the device. Container GPU shows measured process activity and dedicated VRAM where supported.</p>',
        'fa-microchip text-emerald-400', () => fetchStats(true).then(() => openTopCardModal('gpu')));
}

function renderCpuDetailsModal(sys, cpu) {
    const view = escapedView(dashboardData());
    const cpuMeasured = sys.host_cpu_pct != null && Number.isFinite(Number(sys.host_cpu_pct));
    const hostCpuVal = cpuMeasured ? Number(sys.host_cpu_pct) : 0;
    const hostCpuLabel = cpuMeasured ? `${hostCpuVal.toFixed(1)}%` : 'Not measured';
    const dockerTotal = (view.docker_total_cpu || 0).toFixed(1);
    const hostShare = Number(((Number(dockerTotal) / (sys.cpus || 1)) || 0).toFixed(1));

    let allContainers = [];
    if (view.stacks) {
        Object.values(view.stacks).forEach(s => {
            (s.containers || []).forEach(c => allContainers.push(c));
        });
    }
    allContainers.sort((a, b) => b.cpu_perc - a.cpu_perc);
    const topContainers = allContainers.slice(0, 6);

    const flagsHtml = (cpu.flags || []).map(f => `<span class="drawer-flag-chip">${f}</span>`).join('') || '<span class="muted">No flags reported</span>';

    const topTableHtml = topContainers.map(c => `
        <tr>
            <td>
                <button type="button" class="drawer-row-link" data-action="inspect" data-value="${c.name}">
                    <span class="state-dot ${c.health === 'unhealthy' ? 'critical' : ''}"></span>
                    <span class="truncate">${escapeHtml(capitalize(c.display_name || c.name))}</span>
                </button>
            </td>
            <td class="muted">${escapeHtml(capitalize(c.stack))}</td>
            <td class="mono cpu-val">${c.cpu_perc.toFixed(1)}%</td>
            <td class="mono muted">${c.pids}</td>
            <td class="text-right"><button type="button" data-action="inspect" data-value="${c.name}" class="drawer-mini-btn">Inspect</button></td>
        </tr>
    `).join('');

    const content = `
        <div class="drawer-stack">
            <div class="drawer-grid-4">
                <div class="drawer-stat-box">
                    <div class="drawer-stat-label">Model</div>
                    <div class="drawer-stat-value truncate" title="${cpu.model_name || 'Generic CPU'}">${cpu.model_name || 'Generic CPU'}</div>
                    <div class="drawer-stat-sub">${cpu.vendor_id || 'CPU'}</div>
                </div>
                <div class="drawer-stat-box">
                    <div class="drawer-stat-label">Topology</div>
                    <div class="drawer-stat-value">${sys.cpus || 1} Threads</div>
                    <div class="drawer-stat-sub">${cpu.cores_per_socket || Math.max(1, Math.round((sys.cpus || 1) / 2))} Physical Cores</div>
                </div>
                <div class="drawer-stat-box">
                    <div class="drawer-stat-label">Clock &amp; Cache</div>
                    <div class="drawer-stat-value">${cpu.cpu_mhz ? Math.round(cpu.cpu_mhz) + ' MHz' : 'Variable'}</div>
                    <div class="drawer-stat-sub">${cpu.cache_size || 'L3 Cache'}</div>
                </div>
                <div class="drawer-stat-box">
                    <div class="drawer-stat-label">Load Averages</div>
                    <div class="drawer-stat-value">${sys.load_str || '—'}</div>
                    <div class="drawer-stat-sub">1m · 5m · 15m</div>
                </div>
            </div>

            <div class="drawer-section">
                <div class="drawer-section-title">Real-time utilization</div>
                <div class="drawer-meter">
                    <div class="drawer-meter-head"><span>Host Total CPU Load</span><strong class="${cpuMeasured ? 'cpu-val' : 'muted'}">${hostCpuLabel}</strong></div>
                    <div class="thin-bar drawer-bar"><span class="bar-cpu${hostCpuVal >= 90 ? ' critical' : hostCpuVal >= 75 ? ' warning' : ''}" style="width: ${cpuMeasured ? Math.min(100, Math.max(2, hostCpuVal)) : 0}%"></span></div>
                </div>
                <div class="drawer-meter">
                    <div class="drawer-meter-head"><span>Docker Aggregate (${dockerTotal}% cumulative)</span><strong class="ram-val">${hostShare}% of host</strong></div>
                    <div class="thin-bar drawer-bar"><span class="bar-ram" style="width: ${Math.min(100, Math.max(hostShare > 0 ? 2 : 0, hostShare))}%"></span></div>
                </div>
            </div>

            <div class="drawer-section">
                <div class="drawer-section-title">Top CPU consuming containers</div>
                <div class="drawer-table-wrap">
                    <table class="drawer-table">
                        <thead><tr><th>Container</th><th>Stack</th><th>CPU</th><th>PIDs</th><th class="text-right"></th></tr></thead>
                        <tbody>${topTableHtml || '<tr><td colspan="5" class="muted">No active containers found</td></tr>'}</tbody>
                    </table>
                </div>
            </div>

            <details class="raw-details">
                <summary>Hardware flags (${(cpu.flags || []).length})</summary>
                <div class="drawer-flags-wrap">${flagsHtml}</div>
            </details>
        </div>
    `;

    openModal(
        'Host CPU & Processor',
        `${cpu.model_name || 'Central Processing Unit'} · ${sys.cpus || 1} Threads`,
        content,
        '',
        () => { fetchStats(true).then(() => openTopCardModal('cpu')); }
    );
}

function renderMemoryDetailsModal(sys, mem) {
    const view = escapedView(dashboardData());
    let allContainers = [];
    if (view.stacks) {
        Object.values(view.stacks).forEach(s => {
            (s.containers || []).forEach(c => allContainers.push(c));
        });
    }
    allContainers.sort((a, b) => b.mem_used_bytes - a.mem_used_bytes);
    const topContainers = allContainers.slice(0, 6);

    const topTableHtml = topContainers.map(c => `
        <tr>
            <td>
                <button type="button" class="drawer-row-link" data-action="inspect" data-value="${c.name}">
                    <span class="state-dot ${c.health === 'unhealthy' ? 'critical' : ''}"></span>
                    <span class="truncate">${escapeHtml(capitalize(c.display_name || c.name))}</span>
                </button>
            </td>
            <td class="muted">${escapeHtml(capitalize(c.stack))}</td>
            <td class="mono ram-val">${c.mem_used_formatted}</td>
            <td class="mono muted">${c.has_custom_limit ? c.mem_limit_formatted : 'Host RAM'}</td>
            <td class="text-right"><button type="button" data-action="inspect" data-value="${c.name}" class="drawer-mini-btn">Inspect</button></td>
        </tr>
    `).join('');

    const dockerMemPct = Number(view.docker_total_mem_perc || 0);
    const content = `
        <div class="drawer-stack">
            <div class="drawer-grid-4">
                <div class="drawer-stat-box">
                    <div class="drawer-stat-label">Total Physical RAM</div>
                    <div class="drawer-stat-value">${sys.mem_total_formatted || mem.total_formatted || 'Unavailable'}</div>
                    <div class="drawer-stat-sub">Host memory</div>
                </div>
                <div class="drawer-stat-box">
                    <div class="drawer-stat-label">Used (RSS)</div>
                    <div class="drawer-stat-value ram-val">${sys.mem_used_formatted || mem.used_formatted || 'Unavailable'}</div>
                    <div class="drawer-stat-sub">${sys.mem_pct ?? 0}% of Host RAM</div>
                </div>
                <div class="drawer-stat-box">
                    <div class="drawer-stat-label">Available RAM</div>
                    <div class="drawer-stat-value ok-val">${mem.available_formatted || 'N/A'}</div>
                    <div class="drawer-stat-sub">Free + reclaimable</div>
                </div>
                <div class="drawer-stat-box">
                    <div class="drawer-stat-label">Swap Space</div>
                    <div class="drawer-stat-value">${mem.swap_used_formatted || '0 B'}</div>
                    <div class="drawer-stat-sub">of ${mem.swap_total_formatted || '0 B'} (${mem.swap_pct || 0}%)</div>
                </div>
            </div>

            <div class="drawer-section">
                <div class="drawer-section-title">Kernel memory distribution</div>
                <div class="drawer-grid-3">
                    <div class="drawer-stat-box"><div class="drawer-stat-label">Active</div><div class="drawer-stat-value">${mem.active_formatted || '0 B'}</div></div>
                    <div class="drawer-stat-box"><div class="drawer-stat-label">Inactive</div><div class="drawer-stat-value">${mem.inactive_formatted || '0 B'}</div></div>
                    <div class="drawer-stat-box"><div class="drawer-stat-label">Page Cache</div><div class="drawer-stat-value">${mem.cached_formatted || '0 B'}</div></div>
                    <div class="drawer-stat-box"><div class="drawer-stat-label">Buffers</div><div class="drawer-stat-value">${mem.buffers_formatted || '0 B'}</div></div>
                    <div class="drawer-stat-box"><div class="drawer-stat-label">Shared (Shmem)</div><div class="drawer-stat-value">${mem.shmem_formatted || '0 B'}</div></div>
                    <div class="drawer-stat-box"><div class="drawer-stat-label">SReclaimable</div><div class="drawer-stat-value">${mem.sreclaimable_formatted || '0 B'}</div></div>
                </div>
                <div class="drawer-meter" style="margin-top:12px">
                    <div class="drawer-meter-head"><span>Docker Resident Footprint</span><strong class="ram-val">${view.docker_total_mem_str || '0 B'} (${dockerMemPct}% host)</strong></div>
                    <div class="thin-bar drawer-bar"><span class="bar-ram" style="width: ${Math.min(100, Math.max(dockerMemPct > 0 ? 2 : 0, dockerMemPct))}%"></span></div>
                </div>
            </div>

            <div class="drawer-section">
                <div class="drawer-section-title">Top RAM consuming containers</div>
                <div class="drawer-table-wrap">
                    <table class="drawer-table">
                        <thead><tr><th>Container</th><th>Stack</th><th>RAM (RSS)</th><th>Limit</th><th class="text-right"></th></tr></thead>
                        <tbody>${topTableHtml || '<tr><td colspan="5" class="muted">No active containers found</td></tr>'}</tbody>
                    </table>
                </div>
            </div>
        </div>
    `;

    openModal(
        'Host Memory & Swap',
        `${sys.mem_total_formatted || 'Unavailable'} Physical RAM · ${sys.mem_pct ?? 0}% Used`,
        content,
        '',
        () => { fetchStats(true).then(() => openTopCardModal('memory')); }
    );
}

function renderStorageDetailsModal(sys, storage) {
    const devices = storage.devices || [];

    const devicesHtml = devices.length > 0 ? devices.map(d => {
        const partsHtml = (d.partitions || []).map(p => {
            const usage = p.usage || {};
            const pct = usage.pct !== undefined ? usage.pct : 0;
            const barClass = pct > 85 ? 'critical' : pct > 70 ? 'warning' : 'bar-ram';
            return `
            <div class="drawer-stat-box" style="margin-top:8px">
                <div class="drawer-meter-head">
                    <span><strong class="mono">${p.device}</strong> <span class="stats-stack-pill">${p.fstype || 'raw'}</span> ${p.mount ? `<span class="port-chip">${p.mount}</span>` : '<span class="muted">(Unmounted)</span>'}</span>
                    <span class="mono">${usage.used_formatted ? `${usage.used_formatted} / ${usage.total_formatted} (${pct}%)` : (p.size_formatted || 'N/A')}</span>
                </div>
                ${usage.total_bytes ? `<div class="thin-bar drawer-bar" style="margin:6px 0"><span class="${barClass}" style="width: ${Math.min(100, Math.max(2, pct))}%"></span></div><div class="drawer-stat-sub">Free: ${usage.free_formatted || '—'} · ${p.id || p.name}</div>` : `<div class="drawer-stat-sub">Size: ${p.size_formatted}</div>`}
            </div>`;
        }).join('') || '<p class="muted">No partitions detected</p>';

        return `
        <div class="drawer-section">
            <div class="drawer-meter-head" style="margin-bottom:8px">
                <div><strong class="mono">${d.device}</strong> <span class="stats-stack-pill">${d.type}</span><div class="drawer-stat-sub">${d.model || 'Block device'}</div></div>
                <div class="text-right"><div class="drawer-stat-value">${d.size_formatted}</div><div class="drawer-stat-sub">Capacity</div></div>
            </div>
            <div class="drawer-grid-2">
                <div class="drawer-stat-box"><div class="drawer-stat-label">Serial</div><div class="drawer-stat-value">${d.serial || 'N/A'}</div></div>
                <div class="drawer-stat-box"><div class="drawer-stat-label">Disk ID</div><div class="drawer-stat-value truncate" title="${d.id}">${d.id}</div></div>
            </div>
            ${partsHtml}
        </div>`;
    }).join('') : `
        <div class="drawer-section"><p class="muted">Direct sysfs block inspection unavailable. Mounted volumes are reported via standard filesystem queries.</p></div>`;

    const content = `
        <div class="drawer-stack">
            <div class="drawer-grid-3">
                <div class="drawer-stat-box">
                    <div class="drawer-stat-label">Root System Drive</div>
                    <div class="drawer-stat-value">${sys.root_disk ? sys.root_disk.used_formatted : '—'} / ${sys.root_disk ? sys.root_disk.total_formatted : '—'}</div>
                    <div class="drawer-stat-sub">${sys.root_disk ? sys.root_disk.pct : 0}% used (${sys.root_disk ? sys.root_disk.free_formatted : '—'} free)</div>
                </div>
                <div class="drawer-stat-box">
                    <div class="drawer-stat-label">Secondary Data Drive</div>
                    <div class="drawer-stat-value">${sys.data_disk ? sys.data_disk.used_formatted + ' / ' + sys.data_disk.total_formatted : 'None'}</div>
                    <div class="drawer-stat-sub">${sys.data_disk ? sys.data_disk.pct + '% used (' + sys.data_disk.free_formatted + ' free)' : 'Single tier configuration'}</div>
                </div>
                <div class="drawer-stat-box">
                    <div class="drawer-stat-label">Docker Data Root</div>
                    <div class="drawer-stat-value truncate" title="${storage.data_root || '/var/lib/docker'}">${storage.data_root || '/var/lib/docker'}</div>
                    <div class="drawer-stat-sub">Containers &amp; volumes</div>
                </div>
            </div>
            ${devicesHtml}
        </div>
    `;

    openModal(
        'Storage & Filesystems',
        'Physical drives, partitions and mount points',
        content,
        '',
        () => { fetchStats(true).then(() => openTopCardModal('storage')); }
    );
}

function renderSystemDetailsModal(sys, docker) {
    const view = escapedView(dashboardData());
    const runningCount = view.running_containers !== undefined ? view.running_containers : (view.total_containers || 0);
    const totalCount = view.total_containers || runningCount;
    const unhealthyCount = view.unhealthy_containers || 0;

    const content = `
        <div class="drawer-stack">
            <div class="drawer-grid-4">
                <div class="drawer-stat-box"><div class="drawer-stat-label">Operating System</div><div class="drawer-stat-value truncate" title="${docker.os || 'Linux'}">${docker.os || 'Linux'}</div><div class="drawer-stat-sub">${docker.arch || 'Unknown'}</div></div>
                <div class="drawer-stat-box"><div class="drawer-stat-label">Kernel</div><div class="drawer-stat-value truncate" title="${docker.kernel_version || 'Linux'}">${docker.kernel_version || 'Linux'}</div><div class="drawer-stat-sub">Cgroups v${docker.cgroup_version || '2'}</div></div>
                <div class="drawer-stat-box"><div class="drawer-stat-label">System Uptime</div><div class="drawer-stat-value ok-val">${sys.uptime_str || 'N/A'}</div><div class="drawer-stat-sub">Host uptime</div></div>
                <div class="drawer-stat-box"><div class="drawer-stat-label">Active Processes</div><div class="drawer-stat-value">${view.total_pids || 0} PIDs</div><div class="drawer-stat-sub">Across containers</div></div>
            </div>

            <div class="drawer-section">
                <div class="drawer-section-title">Docker engine &amp; runtime</div>
                <div class="drawer-grid-3">
                    <div class="drawer-stat-box"><div class="drawer-stat-label">Docker Engine</div><div class="drawer-stat-value">${docker.docker_version || 'Unknown'}</div><div class="drawer-stat-sub">API ${docker.api_version || 'Unknown'}</div></div>
                    <div class="drawer-stat-box"><div class="drawer-stat-label">Storage Driver</div><div class="drawer-stat-value">${docker.driver || 'overlay2'}</div><div class="drawer-stat-sub">Root storage</div></div>
                    <div class="drawer-stat-box"><div class="drawer-stat-label">containerd / runc</div><div class="drawer-stat-value truncate">${docker.containerd_version || 'Unknown'}</div><div class="drawer-stat-sub">runc ${docker.runc_version || 'Unknown'}</div></div>
                </div>
            </div>

            <div class="drawer-section">
                <div class="drawer-section-title">Container fleet summary</div>
                <div class="drawer-grid-4">
                    <div class="drawer-stat-box"><div class="drawer-stat-label">Running</div><div class="drawer-stat-value ok-val">${runningCount}</div></div>
                    <div class="drawer-stat-box"><div class="drawer-stat-label">Unhealthy</div><div class="drawer-stat-value ${unhealthyCount > 0 ? 'crit-val' : 'muted'}">${unhealthyCount}</div></div>
                    <div class="drawer-stat-box"><div class="drawer-stat-label">Stopped / Exited</div><div class="drawer-stat-value">${Math.max(0, totalCount - runningCount)}</div></div>
                    <div class="drawer-stat-box"><div class="drawer-stat-label">Stacks</div><div class="drawer-stat-value">${view.total_stacks || 0}</div></div>
                </div>
            </div>
        </div>
    `;

    openModal(
        'System & Docker Runtime',
        `${docker.os || 'Linux'} · Kernel ${docker.kernel_version || 'Linux'} · Docker ${docker.docker_version || ''}`,
        content,
        '',
        () => { fetchStats(true).then(() => openTopCardModal('system')); }
    );
}

function dashboardData() {
    if (!latestData) return null;
    const stacks = new Map();
    for (const source of Object.values(latestData.stacks || {})) {
        for (const original of source.containers || []) {
            const rawStack = stackAssignments.get(original.name) || original.stack || source.name;
            const name = capitalize(rawStack);
            const displayName = capitalize(original.display_name || original.name);
            const c = {
                ...original,
                stack: name,
                display_name: displayName,
                stack_source: stackAssignments.has(original.name) ? 'manual' : original.stack_source
            };
            if (!stacks.has(name)) stacks.set(name, {name, rawName: source.name || original.stack || rawStack, containers: [], total_cpu: 0, total_mem_bytes: 0, total_pids: 0, healthy_count: 0, total_containers: 0});
            const stack = stacks.get(name);
            stack.containers.push(c);
            stack.total_cpu += c.cpu_perc || 0;
            stack.total_mem_bytes += c.mem_used_bytes || 0;
            stack.total_pids += c.pids || 0;
            stack.healthy_count += ['healthy', 'running'].includes(c.health) ? 1 : 0;
            stack.total_containers++;
        }
    }
    for (const stack of stacks.values()) {
        stack.total_mem_formatted = formatBytesNoDec(stack.total_mem_bytes);
        stack.host_mem_perc = latestData.host_total_mem_bytes ? stack.total_mem_bytes / latestData.host_total_mem_bytes * 100 : 0;
        stack.docker_mem_share = latestData.docker_total_mem_bytes ? Math.round(stack.total_mem_bytes / latestData.docker_total_mem_bytes * 100) : 0;
    }
    return {...latestData, stacks: Object.fromEntries(stacks), total_stacks: stacks.size};
}

function organizeStacks(preselect = '') {
    if (!latestData) return;
    const data = dashboardData();
    const containers = Object.values(data.stacks).flatMap(s => s.containers).sort((a, b) => (a.display_name || a.name).localeCompare(b.display_name || b.name));
    const reasons = {label: 'Stack label', compose: 'Compose project', swarm: 'Swarm stack', image: 'Same image', standalone: 'No stack metadata', manual: 'Your choice'};
    openModal('Organize stacks', 'Select containers, then choose an existing stack or create one.', `
        <div class="space-y-3">
            <p class="text-xs text-slate-400">Your choices are saved in this browser and survive container recreation with the same name. Use a dockpit.stack label to share a stack with everyone.</p>
            <label class="block text-sm text-slate-300">Find containers
                <input id="stackSearch" type="search" class="w-full mt-1 p-2 rounded-lg bg-slate-950 border border-slate-700" placeholder="Name, stack or image">
            </label>
            <div class="flex items-center gap-3 text-xs text-slate-300">
                <button data-action="stack-select" class="px-3 py-2 rounded-lg bg-slate-800">Select visible</button>
                <button data-action="stack-clear" class="px-3 py-2 rounded-lg bg-slate-800">Clear selection</button>
                <span id="stackSelection" role="status"></span>
            </div>
            <div id="stackChoices" class="stack-choices border border-slate-800 rounded-xl divide-y divide-slate-800">
                ${containers.map(c => {
                    const displayName = capitalize(c.display_name || c.name);
                    const stackName = capitalize(c.stack);
                    return `<label class="stack-choice flex items-center gap-3 p-3 cursor-pointer hover:bg-slate-800" data-search="${escapeHtml([displayName, c.name, stackName, c.image].join(' ').toLowerCase())}">
                    <input type="checkbox" value="${escapeHtml(c.name)}" ${c.name === preselect ? 'checked' : ''}>
                    <span class="min-w-0"><strong class="block text-sm text-white break-all">${escapeHtml(displayName)}</strong>
                    <span class="block text-xs text-slate-400 break-all">${escapeHtml(stackName)} · ${reasons[c.stack_source] || 'Automatic'} · ${escapeHtml(c.image)}</span></span>
                </label>`;
                }).join('')}
            </div>
            <label class="block text-sm text-slate-300">Destination stack
                <input id="stackDestination" maxlength="120" list="stackNames" class="w-full mt-1 p-2 rounded-lg bg-slate-950 border border-slate-700" placeholder="Choose a stack or type a new name">
                <datalist id="stackNames">${Object.keys(data.stacks).sort().map(name => `<option value="${escapeHtml(capitalize(name))}"></option>`).join('')}</datalist>
            </label>
            <div class="flex flex-wrap gap-2">
                <button data-action="stack-assign" class="px-3 py-2 text-sm rounded-lg bg-indigo-600 text-white">Move selected</button>
                <button data-action="stack-reset" class="px-3 py-2 text-sm rounded-lg bg-slate-800 text-slate-300">Use automatic grouping</button>
            </div>
            <p id="stackFeedback" role="status" class="text-xs text-amber-300"></p>
        </div>`, 'fa-layer-group text-indigo-400', () => organizeStacks(), false);
    const search = document.getElementById('stackSearch');
    search.addEventListener('input', () => {
        const q = search.value.trim().toLowerCase();
        document.querySelectorAll('.stack-choice').forEach(row => { row.hidden = !row.dataset.search.includes(q); });
    });
    document.getElementById('stackChoices').addEventListener('change', updateStackSelection);
    updateStackSelection();
}

function updateStackSelection() {
    const count = document.querySelectorAll('#stackChoices input:checked').length;
    document.getElementById('stackSelection').textContent = `${count} selected`;
}

function assignStack(reset = false) {
    const selected = [...document.querySelectorAll('#stackChoices input:checked')];
    const destination = capitalize(document.getElementById('stackDestination').value.trim());
    if (!selected.length || (!reset && !destination)) {
        document.getElementById('stackFeedback').textContent = !selected.length ? 'Select at least one container.' : 'Enter a stack name.';
        return;
    }
    const previous = new Map(stackAssignments);
    selected.forEach(input => { if (reset) stackAssignments.delete(input.value); else stackAssignments.set(input.value, destination); });
    // A saved organization should never silently disappear after a reload.
    if (!savePreferences()) {
        stackAssignments.clear();
        previous.forEach((value, key) => stackAssignments.set(key, value));
        document.getElementById('stackFeedback').textContent = 'Could not save. Allow browser storage and try again.';
        return;
    }
    if (!reset) expandedStacks.add(destination);
    renderDashboard();
    updateTopKPIs(dashboardData());
    closeModal();
}

// Stable list ordering and usage graphs state
const renderedStacks = new Map();
const openStackUsages = new Set();
const activeStackCharts = new Map();
let containerChart = null;
let activeDrawerContainerName = null;
let activeDrawerTab = 'usage';
let currentStackOrder = [];
let pendingStackOrder = null;
let lastOrderEvalTime = 0;
let isPointerOverList = false;
let hasInitialRendered = false;

function isUserEngaged() {
    const hasExpanded = expandedStacks.size > 0;
    const modalOpen = !document.getElementById('modalOverlay').classList.contains('hidden');
    const hasOpenUsage = openStackUsages.size > 0;
    return hasExpanded || modalOpen || hasOpenUsage || isPointerOverList;
}

function updateOrderPausedPill() {
    const pill = document.getElementById('orderPausedPill');
    if (!pill) return;
    const shouldShow = Boolean(pendingStackOrder && isUserEngaged());
    pill.hidden = !shouldShow;
}

function checkAutoResort() {
    if (!isUserEngaged() && pendingStackOrder) {
        renderDashboard(true);
    }
}

function hysteresisSort(items, prevKeyOrder, sortBy) {
    if (sortBy === 'name') {
        return [...items].sort((a, b) => (a.display_name || a.name).localeCompare(b.display_name || b.name));
    }
    const getVal = item => {
        if (sortBy === 'cpu') return item.total_cpu ?? item.cpu_perc ?? 0;
        if (sortBy === 'mem') return item.total_mem_bytes ?? item.mem_used_bytes ?? 0;
        if (sortBy === 'containers') return item.total_containers ?? 1;
        return 0;
    };
    const prevIndexMap = new Map();
    (prevKeyOrder || []).forEach((key, idx) => prevIndexMap.set(key, idx));

    const sorted = [...items];
    sorted.sort((a, b) => {
        const hasA = prevIndexMap.has(a.key);
        const hasB = prevIndexMap.has(b.key);
        if (hasA && hasB) return prevIndexMap.get(a.key) - prevIndexMap.get(b.key);
        if (hasA) return -1;
        if (hasB) return 1;
        return getVal(b) - getVal(a) || (a.display_name || a.name).localeCompare(b.display_name || b.name);
    });

    let changed = true;
    let maxPasses = sorted.length;
    while (changed && maxPasses-- > 0) {
        changed = false;
        for (let i = 0; i < sorted.length - 1; i++) {
            const a = sorted[i];
            const b = sorted[i + 1];
            const valA = getVal(a);
            const valB = getVal(b);

            const margin = sortBy === 'cpu' ? Math.max(valA * 0.10, 0.05) :
                           sortBy === 'mem' ? valA * 0.10 :
                           sortBy === 'containers' ? 0.5 : 0;
            const overtakes = (valB - valA) > margin;
            const tiedAndNameWins = (valA === valB) && (b.name.localeCompare(a.name) < 0);

            if (overtakes || tiedAndNameWins) {
                sorted[i] = b;
                sorted[i + 1] = a;
                changed = true;
            }
        }
    }
    return sorted;
}

function createStackNode(key) {
    const section = document.createElement('section');
    section.className = 'stack-group';
    section.dataset.stackKey = key;

    const row = document.createElement('div');
    row.className = 'stack-row';
    row.setAttribute('role', 'button');
    row.setAttribute('tabindex', '0');
    row.dataset.action = 'stack';
    row.dataset.value = key;

    const nameCol = document.createElement('div');
    nameCol.className = 'stack-name';
    const dot = document.createElement('span');
    dot.className = 'state-dot';
    const title = document.createElement('h2');
    title.className = 'stack-title';
    const count = document.createElement('span');
    count.className = 'stack-count';
    nameCol.append(dot, title, count);

    const cpuMetric = document.createElement('div');
    cpuMetric.className = 'row-metric';
    const cpuVal = document.createElement('span');
    cpuVal.className = 'row-val';
    const cpuThinBar = document.createElement('span');
    cpuThinBar.className = 'thin-bar';
    const cpuBar = document.createElement('span');
    cpuThinBar.appendChild(cpuBar);
    cpuMetric.append(cpuVal, cpuThinBar);

    const memMetric = document.createElement('div');
    memMetric.className = 'row-metric';
    const memVal = document.createElement('span');
    memVal.className = 'row-val';
    const memThinBar = document.createElement('span');
    memThinBar.className = 'thin-bar';
    const memBar = document.createElement('span');
    memThinBar.appendChild(memBar);
    memMetric.append(memVal, memThinBar);

    const actionsCol = document.createElement('div');
    actionsCol.className = 'stack-actions';

    const chevron = document.createElement('span');
    chevron.className = 'stack-chevron';
    chevron.setAttribute('aria-hidden', 'true');
    chevron.innerHTML = '<i class="fa-solid fa-chevron-right"></i>';

    row.append(nameCol, cpuMetric, memMetric, actionsCol, chevron);

    const usagePanel = document.createElement('div');
    usagePanel.className = 'stack-usage-panel';
    usagePanel.hidden = true;

    const containersWrap = document.createElement('div');
    containersWrap.className = 'stack-containers';
    containersWrap.hidden = true;

    section.append(row, usagePanel, containersWrap);

    return {
        section,
        row,
        dot,
        title,
        count,
        cpuMetric,
        cpuVal,
        cpuBar,
        memMetric,
        memVal,
        memBar,
        actionsCol,
        chevron,
        usagePanel,
        containersWrap,
        containers: new Map(),
        containerOrder: []
    };
}

function createContainerNode(name) {
    const row = document.createElement('div');
    row.className = 'container-row';
    row.setAttribute('role', 'button');
    row.setAttribute('tabindex', '0');
    row.dataset.action = 'inspect';
    row.dataset.value = name;
    row.dataset.containerKey = name;

    const nameCol = document.createElement('div');
    nameCol.className = 'container-col-name';
    const dot = document.createElement('span');
    dot.className = 'state-dot';
    const title = document.createElement('strong');
    title.className = 'container-title';
    const stateLabel = document.createElement('span');
    stateLabel.className = 'container-state-label';
    nameCol.append(dot, title, stateLabel);

    const cpuMetric = document.createElement('div');
    cpuMetric.className = 'row-metric';
    const cpuVal = document.createElement('span');
    cpuVal.className = 'row-val';
    const cpuThinBar = document.createElement('span');
    cpuThinBar.className = 'thin-bar';
    const cpuBar = document.createElement('span');
    cpuThinBar.appendChild(cpuBar);
    cpuMetric.append(cpuVal, cpuThinBar);

    const memMetric = document.createElement('div');
    memMetric.className = 'row-metric';
    const memVal = document.createElement('span');
    memVal.className = 'row-val';
    const memThinBar = document.createElement('span');
    memThinBar.className = 'thin-bar';
    const memBar = document.createElement('span');
    memThinBar.appendChild(memBar);
    memMetric.append(memVal, memThinBar);

    const actionsCol = document.createElement('div');
    actionsCol.className = 'container-actions';
    const extraMeta = document.createElement('span');
    extraMeta.className = 'container-extra-meta flex items-center gap-2 truncate';
    const logsBtn = document.createElement('button');
    logsBtn.className = 'container-btn-logs';
    logsBtn.dataset.action = 'logs';
    logsBtn.dataset.value = name;
    logsBtn.textContent = 'Logs';
    actionsCol.append(extraMeta, logsBtn);

    const trigger = document.createElement('span');
    trigger.className = 'container-drawer-trigger';
    trigger.setAttribute('aria-hidden', 'true');
    trigger.innerHTML = '&rsaquo;';

    row.append(nameCol, cpuMetric, memMetric, actionsCol, trigger);

    row.addEventListener('pointerenter', () => {
        const parentStack = row.closest('.stack-group')?.dataset?.stackKey;
        if (parentStack && activeStackCharts.has(parentStack)) {
            activeStackCharts.get(parentStack).setHighlight(name);
        }
    });
    row.addEventListener('pointerleave', () => {
        const parentStack = row.closest('.stack-group')?.dataset?.stackKey;
        if (parentStack && activeStackCharts.has(parentStack)) {
            activeStackCharts.get(parentStack).setHighlight(null);
        }
    });

    return {
        row,
        dot,
        title,
        stateLabel,
        cpuMetric,
        cpuVal,
        cpuBar,
        memMetric,
        memVal,
        memBar,
        actionsCol,
        extraMeta,
        logsBtn,
        trigger
    };
}

function patchStackNode(node, stack, isExpanded, maxCpu, maxMemBytes, cpus, hostMemTotal) {
    const state = stack.containers.some(needsAttention) ? 'warning' : stack.containers.some(isRunning) ? '' : 'inactive';
    const cpuBarWidth = calcBarWidth(stack.total_cpu, maxCpu);
    const memBarWidth = calcBarWidth(stack.total_mem_bytes, maxMemBytes);
    const hostCpuPct = stack.total_cpu / cpus;
    const hostMemPct = stack.host_mem_perc || (stack.total_mem_bytes / hostMemTotal * 100);

    node.row.setAttribute('aria-expanded', isExpanded ? 'true' : 'false');
    node.dot.className = `state-dot ${state}`;
    const stackTitle = capitalize(stack.name);
    if (node.title.textContent !== stackTitle) node.title.textContent = stackTitle;
    const countVal = stack.displayContainers.length;
    const countText = `${countVal} ${countVal === 1 ? 'container' : 'containers'}`;
    if (node.count.textContent !== countText) node.count.textContent = countText;

    const cpuText = `${stack.total_cpu.toFixed(1)}%`;
    if (node.cpuVal.textContent !== cpuText) node.cpuVal.textContent = cpuText;
    const cpuHostText = Number.isFinite(hostCpuPct) ? ` (${hostCpuPct.toFixed(1)}% of host)` : '';
    node.cpuMetric.title = `${cpuText}${cpuHostText}`;
    node.cpuBar.style.width = `${Math.max(0, Math.min(100, cpuBarWidth))}%`;
    node.cpuBar.className = hostCpuPct > 25 ? 'warning' : 'bar-cpu';

    const memText = formatMemBytes(stack.total_mem_bytes);
    if (node.memVal.textContent !== memText) node.memVal.textContent = memText;
    const memHostText = Number.isFinite(hostMemPct) ? ` (${hostMemPct.toFixed(1)}% of host)` : '';
    node.memMetric.title = `${memText}${memHostText}`;
    node.memBar.style.width = `${Math.max(0, Math.min(100, memBarWidth))}%`;
    node.memBar.className = hostMemPct > 25 ? 'warning' : 'bar-mem';

    node.containersWrap.hidden = !isExpanded;

    // Stack Usage button in actionsCol when expanded
    let usageBtn = node.actionsCol.querySelector('.stack-btn-usage');
    if (isExpanded) {
        if (!usageBtn) {
            usageBtn = document.createElement('button');
            usageBtn.className = 'stack-btn-usage';
            usageBtn.dataset.action = 'stack-usage';
            usageBtn.dataset.value = stack.name;
            usageBtn.innerHTML = '<i class="fa-solid fa-chart-area"></i> Usage';
            node.actionsCol.appendChild(usageBtn);
        }
        usageBtn.setAttribute('aria-pressed', openStackUsages.has(stack.name) ? 'true' : 'false');
        const activeChart = activeStackCharts.get(stack.name);
        if (activeChart) {
            activeChart.options.containers = stack.displayContainers.map(c => c.name);
        }
    } else {
        if (usageBtn) usageBtn.remove();
        if (openStackUsages.has(stack.name)) {
            openStackUsages.delete(stack.name);
            activeStackCharts.get(stack.name)?.destroy();
            activeStackCharts.delete(stack.name);
            node.usagePanel.hidden = true;
            node.usagePanel.innerHTML = '';
        }
    }
}

function toggleStackUsage(stackName) {
    const node = renderedStacks.get(stackName);
    if (!node) return;
    if (openStackUsages.has(stackName)) {
        openStackUsages.delete(stackName);
        activeStackCharts.get(stackName)?.destroy();
        activeStackCharts.delete(stackName);
        node.usagePanel.hidden = true;
        node.usagePanel.innerHTML = '';
        const btn = node.actionsCol.querySelector('.stack-btn-usage');
        if (btn) btn.setAttribute('aria-pressed', 'false');
    } else {
        openStackUsages.add(stackName);
        node.usagePanel.hidden = false;
        node.usagePanel.innerHTML = `
            <section class="history-panel stack-history-panel" aria-label="${escapeHtml(stackName)} resource history">
                <div class="chart-heading">
                    <span>${escapeHtml(stackName)} stack activity <span class="chart-legend">CPU <span class="muted">/ RAM (stacked)</span></span></span>
                    <div class="segmented chart-ranges" aria-label="History range">
                        <button type="button" data-range="300" aria-pressed="true">5m</button>
                        <button type="button" data-range="900" aria-pressed="false">15m</button>
                        <button type="button" data-range="3600" aria-pressed="false">1h</button>
                        <button type="button" data-range="86400" aria-pressed="false">24h</button>
                        <button type="button" data-range="604800" aria-pressed="false">7d</button>
                    </div>
                </div>
                <div class="chart-wrap">
                    <canvas role="img" aria-label="${escapeHtml(stackName)} resource history"></canvas>
                    <div class="history-tooltip" hidden></div>
                </div>
                <div class="chart-footer">
                    <span class="stack-history-status">Collecting samples…</span>
                    <span>Per-container stacked area</span>
                </div>
            </section>
        `;
        const canvas = node.usagePanel.querySelector('canvas');
        const tooltip = node.usagePanel.querySelector('.history-tooltip');
        const status = node.usagePanel.querySelector('.stack-history-status');
        const view = dashboardData();
        const stackObj = view?.stacks?.[stackName];
        const containerNames = stackObj?.containers?.map(c => c.name) || [];
        const rawStackName = stackObj?.rawName || stackName;
        const chart = new HistoryChart(canvas, tooltip, status, {
            type: 'stack',
            name: stackName,
            rawName: rawStackName,
            containers: containerNames,
            panel: node.usagePanel
        });
        activeStackCharts.set(stackName, chart);
        chart.start();
        const btn = node.actionsCol.querySelector('.stack-btn-usage');
        if (btn) btn.setAttribute('aria-pressed', 'true');
    }
    updateOrderPausedPill();
}

function patchContainerNode(node, container, maxCpu, maxMemBytes, cpus, hostMemTotal) {
    const state = needsAttention(container) ? 'warning' : isRunning(container) ? '' : 'inactive';
    const cCpuBarWidth = container.cpu_perc > 0 ? Math.max(3, Math.min(100, (container.cpu_perc / maxCpu) * 100)) : 0;
    const cMemBarWidth = container.mem_used_bytes > 0 ? Math.max(3, Math.min(100, (container.mem_used_bytes / maxMemBytes) * 100)) : 0;
    const cHostCpuPct = container.cpu_perc / cpus;
    const cHostMemPct = (container.mem_used_bytes / hostMemTotal) * 100;

    node.dot.className = `state-dot ${state}`;
    const displayName = capitalize(container.display_name || container.name);
    if (node.title.textContent !== displayName) node.title.textContent = displayName;
    const stateText = isStopped(container) ? 'stopped' : (container.health || container.state || '');
    if (node.stateLabel.textContent !== stateText) node.stateLabel.textContent = stateText;

    const cpuText = `${container.cpu_perc.toFixed(1)}%`;
    if (node.cpuVal.textContent !== cpuText) node.cpuVal.textContent = cpuText;
    const cpuHostText = Number.isFinite(cHostCpuPct) ? ` (${cHostCpuPct.toFixed(1)}% of host)` : '';
    node.cpuMetric.title = `${cpuText}${cpuHostText}`;
    node.cpuBar.style.width = `${Math.max(0, Math.min(100, cCpuBarWidth))}%`;
    node.cpuBar.className = cHostCpuPct > 25 ? 'warning' : 'bar-cpu';

    const memText = container.mem_used_formatted || '0 B';
    if (node.memVal.textContent !== memText) node.memVal.textContent = memText;
    const memHostText = Number.isFinite(cHostMemPct) ? ` (${cHostMemPct.toFixed(1)}% of host)` : '';
    node.memMetric.title = `${memText}${memHostText}`;
    node.memBar.style.width = `${Math.max(0, Math.min(100, cMemBarWidth))}%`;
    node.memBar.className = cHostMemPct > 25 ? 'warning' : 'bar-mem';

    let extraHtml = '';
    if (container.gpu_stats_available) {
        const gpuPct = container.gpu_perc == null ? 'Unavailable' : `${container.gpu_perc.toFixed(1)}%`;
        const vram = container.gpu_memory_bytes == null ? 'Unavailable' : formatMemBytes(container.gpu_memory_bytes);
        extraHtml += `<span class="container-gpu-meta">GPU ${escapeHtml(gpuPct)} · VRAM ${escapeHtml(vram)}</span>`;
    }
    if (container.ports) {
        const portLinks = container.ports.split(',').filter(Boolean).map(port => {
            const match = port.match(/(?:^|:)(\d+)->/);
            return match ? `<a href="${escapeHtml(portUrl(match[1]))}" target="_blank" rel="noopener noreferrer">${escapeHtml(port.trim())}</a>` : escapeHtml(port);
        }).join(' · ');
        if (portLinks) extraHtml += `<span class="container-ports-meta">${portLinks}</span>`;
    }
    if (container.url) {
        extraHtml += `<a href="${escapeHtml(container.url)}" target="_blank" rel="noopener noreferrer" class="container-app-link">Open app</a>`;
    }
    if (node.extraMeta.innerHTML !== extraHtml) node.extraMeta.innerHTML = extraHtml;
}

function calcBarWidth(val, max) {
    if (!val || val <= 0) return 0;
    return Math.max(3, Math.min(100, (val / max) * 100));
}

function applyStackOrder(orderedKeys) {
    const container = document.getElementById('stacksContainer');
    if (!container) return;
    const isReduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    const firstTops = new Map();
    if (!isReduced) {
        for (const child of container.children) {
            if (child.dataset && child.dataset.stackKey) {
                firstTops.set(child.dataset.stackKey, child.getBoundingClientRect().top);
            }
        }
    }

    for (const key of orderedKeys) {
        const node = renderedStacks.get(key);
        if (node && node.section) {
            container.appendChild(node.section);
        }
    }
    currentStackOrder = [...orderedKeys];

    if (!isReduced) {
        for (const child of container.children) {
            const key = child.dataset?.stackKey;
            if (key && firstTops.has(key)) {
                const firstTop = firstTops.get(key);
                const lastTop = child.getBoundingClientRect().top;
                const deltaY = firstTop - lastTop;
                if (Math.abs(deltaY) > 1) {
                    child.style.transform = `translateY(${deltaY}px)`;
                    child.style.transition = 'none';
                    requestAnimationFrame(() => {
                        child.style.transition = 'transform 200ms cubic-bezier(0.2, 0, 0, 1)';
                        child.style.transform = '';
                        const cleanup = () => {
                            child.style.transition = '';
                            child.removeEventListener('transitionend', cleanup);
                        };
                        child.addEventListener('transitionend', cleanup, { once: true });
                    });
                }
            }
        }
    }
}

function renderDashboard(forceOrder = false) {
    const view = dashboardData();
    if (!latestData || !view.stacks) return;

    savePreferences();
    const q = (document.getElementById('searchInput').value || '').toLowerCase().trim();
    const sortBy = document.getElementById('sortBy').value;
    const containerEl = document.getElementById('stacksContainer');

    let stackKeys = Object.keys(view.stacks);
    let filtered = [];

    for (const key of stackKeys) {
        const s = view.stacks[key];
        const matchesStack = key.toLowerCase().includes(q);

        const matchingContainers = s.containers.filter(c => {
            const matchesSearch = matchesStack ||
                   c.name.toLowerCase().includes(q) ||
                   (c.display_name || '').toLowerCase().includes(q) ||
                   c.image.toLowerCase().includes(q) ||
                   c.service.toLowerCase().includes(q) ||
                   (c.storage_tier && c.storage_tier.toLowerCase().includes(q)) ||
                   (c.ports && c.ports.toLowerCase().includes(q));

            if (!matchesSearch) return false;

            return matchesQuickFilter(c, activeQuickFilter);
        });

        if (matchingContainers.length > 0) {
            filtered.push({
                ...s,
                key,
                displayContainers: matchingContainers
            });
        }
    }

    if (filtered.length === 0) {
        containerEl.innerHTML = `
            <div class="glass-card rounded-2xl p-12 text-center text-slate-400">
                <i class="fa-solid fa-filter-circle-xmark text-3xl mb-3 text-slate-500"></i>
                <p class="font-medium text-slate-300">No containers matching the criteria</p>
                <p class="text-xs text-slate-500 mt-1">Try resetting search filters or selecting another quick filter</p>
            </div>
        `;
        renderedStacks.clear();
        currentStackOrder = [];
        pendingStackOrder = null;
        updateOrderPausedPill();
        return;
    }

    // Clear empty state message if it was shown
    const emptyState = containerEl.querySelector('.glass-card');
    if (emptyState) {
        containerEl.innerHTML = '';
        renderedStacks.clear();
        currentStackOrder = [];
    }

    // Determine the heaviest visible row for bar scaling
    let maxCpu = 0;
    let maxMemBytes = 0;
    const cpus = latestData.system?.cpus || 1;
    const hostMemTotal = latestData.system?.mem_total_bytes || 1;

    for (const stack of filtered) {
        if (stack.total_cpu > maxCpu) maxCpu = stack.total_cpu;
        if (stack.total_mem_bytes > maxMemBytes) maxMemBytes = stack.total_mem_bytes;
        const isExp = (q && q.length > 0) || expandedStacks.has(stack.key);
        if (isExp) {
            for (const c of stack.displayContainers) {
                if (c.cpu_perc > maxCpu) maxCpu = c.cpu_perc;
                if (c.mem_used_bytes > maxMemBytes) maxMemBytes = c.mem_used_bytes;
            }
        }
    }
    if (maxCpu <= 0) maxCpu = 1;
    if (maxMemBytes <= 0) maxMemBytes = 1;

    // Prune removed stacks from DOM & map
    const activeStackKeys = new Set(filtered.map(s => s.key));
    for (const [key, node] of renderedStacks.entries()) {
        if (!activeStackKeys.has(key)) {
            node.section.remove();
            renderedStacks.delete(key);
        }
    }

    // Patch or create stack & container DOM elements
    for (const stack of filtered) {
        let node = renderedStacks.get(stack.key);
        if (!node) {
            node = createStackNode(stack.key);
            renderedStacks.set(stack.key, node);
            containerEl.appendChild(node.section);
        }

        const isExpanded = (q && q.length > 0) || expandedStacks.has(stack.key);
        patchStackNode(node, stack, isExpanded, maxCpu, maxMemBytes, cpus, hostMemTotal);

        if (isExpanded) {
            // Update container rows inside stack
            const activeContainerKeys = new Set(stack.displayContainers.map(c => c.name));
            for (const [cName, cNode] of node.containers.entries()) {
                if (!activeContainerKeys.has(cName)) {
                    cNode.row.remove();
                    node.containers.delete(cName);
                }
            }

            // Containers stable sort
            const sortedContainers = hysteresisSort(
                stack.displayContainers.map(c => ({ ...c, key: c.name })),
                node.containerOrder,
                sortBy === 'name' ? 'name' : 'cpu'
            );
            node.containerOrder = sortedContainers.map(c => c.key);

            for (let i = 0; i < sortedContainers.length; i++) {
                const c = sortedContainers[i];
                let cNode = node.containers.get(c.name);
                if (!cNode) {
                    cNode = createContainerNode(c.name);
                    node.containers.set(c.name, cNode);
                    node.containersWrap.appendChild(cNode.row);
                }
                patchContainerNode(cNode, c, maxCpu, maxMemBytes, cpus, hostMemTotal);
                if (node.containersWrap.children[i] !== cNode.row) {
                    node.containersWrap.appendChild(cNode.row);
                }
            }
        } else if (node.containers.size > 0) {
            node.containersWrap.replaceChildren();
            node.containers.clear();
            node.containerOrder = [];
        }
    }

    // Expand/collapse button state
    const allExpanded = Object.keys(view.stacks).every(key => expandedStacks.has(key));
    const expand = document.getElementById('expandAll');
    if (expand) {
        expand.setAttribute('aria-label', allExpanded ? 'Collapse all stacks' : 'Expand all stacks');
        expand.title = expand.getAttribute('aria-label');
        expand.textContent = allExpanded ? '−' : '↕';
    }

    // Ordering evaluation (decoupled from refresh)
    const idealStacks = hysteresisSort(filtered, currentStackOrder, sortBy);
    const idealKeys = idealStacks.map(s => s.key);
    const now = Date.now();

    if (!hasInitialRendered || forceOrder) {
        applyStackOrder(idealKeys);
        lastOrderEvalTime = now;
        pendingStackOrder = null;
        hasInitialRendered = true;
        updateOrderPausedPill();
    } else {
        const orderChanged = idealKeys.length !== currentStackOrder.length || idealKeys.some((k, i) => k !== currentStackOrder[i]);
        if (orderChanged) {
            if (isUserEngaged()) {
                pendingStackOrder = idealKeys;
                updateOrderPausedPill();
            } else if (now - lastOrderEvalTime >= 10000) {
                applyStackOrder(idealKeys);
                lastOrderEvalTime = now;
                pendingStackOrder = null;
                updateOrderPausedPill();
            }
        } else {
            pendingStackOrder = null;
            updateOrderPausedPill();
            if (now - lastOrderEvalTime >= 10000) lastOrderEvalTime = now;
        }
    }
}

// Stopped containers may be retired, manually stopped, or completed jobs.
// A stop alone does not establish a failure or an expectation to keep running.
function needsAttention(c) { return ['unhealthy','dead','restarting'].includes(c.health); }
function isRunning(c) { return c.state === 'running' || (!c.state && ['healthy','running','unhealthy','starting'].includes(c.health)); }
function isStopped(c) { return (c.state || c.health) === 'exited'; }
function matchesQuickFilter(c, filter) {
    if (filter === 'issues') return needsAttention(c);
    if (filter === 'running') return isRunning(c);
    if (filter === 'stopped') return isStopped(c);
    if (filter === 'paused') return (c.state || c.health) === 'paused';
    if (filter === 'starting') return c.health === 'starting' || (c.state || c.health) === 'created';
    if (filter === 'ports') return /->/.test(c.ports || '');
    return true;
}
function rowMetric(label, barWidthPct, hostPct, isHigh) {
    const width = Math.max(0, Math.min(100, barWidthPct || 0));
    const hostText = Number.isFinite(hostPct) ? `${hostPct.toFixed(1)}% of host` : '';
    const tooltip = hostText ? `${label} (${hostText})` : label;
    const barClass = isHigh ? 'warning' : '';
    return `<div class="row-metric" title="${escapeHtml(tooltip)}"><span>${escapeHtml(label)}</span><span class="thin-bar"><span class="${barClass}" style="width:${width}%"></span></span></div>`;
}
function renderContainerRow(container, maxCpu, maxMemBytes) {
    const c = escapedView(container);
    const cpus = latestData.system?.cpus || 1;
    const hostMemTotal = latestData.system?.mem_total_bytes || 1;
    const cCpuBarWidth = container.cpu_perc > 0 ? Math.max(3, Math.min(100, (container.cpu_perc / maxCpu) * 100)) : 0;
    const cMemBarWidth = container.mem_used_bytes > 0 ? Math.max(3, Math.min(100, (container.mem_used_bytes / maxMemBytes) * 100)) : 0;
    const cHostCpuPct = container.cpu_perc / cpus;
    const cHostMemPct = (container.mem_used_bytes / hostMemTotal) * 100;

    return `<div class="container-row" role="button" tabindex="0" data-action="inspect" data-value="${escapeHtml(c.name)}">
        <div class="container-col-name">
            <span class="state-dot ${needsAttention(container) ? 'warning' : isRunning(container) ? '' : 'inactive'}"></span>
            <strong class="container-title">${escapeHtml(capitalize(c.display_name || c.name))}</strong>
            <span class="container-state-label">${escapeHtml(isStopped(container) ? 'stopped' : (c.health || c.state || ''))}</span>
        </div>
        ${rowMetric(`${c.cpu_perc.toFixed(1)}%`, cCpuBarWidth, cHostCpuPct, cHostCpuPct > 25)}
        ${rowMetric(c.mem_used_formatted || '0 B', cMemBarWidth, cHostMemPct, cHostMemPct > 25)}
        <div></div>
        <span class="container-drawer-trigger" aria-hidden="true">&rsaquo;</span>
    </div>`;
}

function switchDrawerTab(tabName) {
    activeDrawerTab = tabName;
    document.querySelectorAll('.drawer-tab-btn').forEach(btn => {
        btn.setAttribute('aria-selected', btn.dataset.drawerTab === tabName ? 'true' : 'false');
    });
    const usagePane = document.getElementById('drawerTabUsage');
    const detailsPane = document.getElementById('drawerTabDetails');
    const logsPane = document.getElementById('drawerTabLogs');
    if (usagePane) usagePane.hidden = (tabName !== 'usage');
    if (detailsPane) detailsPane.hidden = (tabName !== 'details');
    if (logsPane) logsPane.hidden = (tabName !== 'logs');

    if (tabName === 'usage') {
        containerChart?.start();
        stopLogs();
    } else if (tabName === 'logs') {
        containerChart?.stop();
        if (logState) refreshLogs();
    } else {
        containerChart?.stop();
        stopLogs();
    }
}

async function inspectContainer(name, initialTab = 'usage', initialRange = 300) {
    const validRanges = [300, 900, 3600, 86400, 604800];
    const startRange = validRanges.includes(Number(initialRange)) ? Number(initialRange) : 300;
    const c = findContainer(name);
    const rawName = c ? c.name : name;
    activeDrawerContainerName = rawName;
    activeDrawerTab = initialTab;
    const displayName = capitalize(c ? (c.display_name || c.name) : name);
    const title = displayName;
    const stackName = capitalize(c ? c.stack : '');
    const subtitle = c ? `${stackName} · ${isStopped(c) ? 'Stopped' : (c.health || c.state || 'Running')}` : 'Container details';

    const formattedImage = c ? formatImageName(c.image) : '—';
    const portsHtml = c ? renderPortChips(c.ports) : '<span class="muted text-xs">No ports published</span>';
    const netRx = c?.net_rx || '—';
    const netTx = c?.net_tx || '—';
    const cpuStr = c ? `${c.cpu_perc.toFixed(1)}%` : '—';
    const ramStr = c ? (c.mem_used_formatted || '0 B') : '—';

    const initialContent = `
        <div id="drawerTabUsage" class="space-y-4"${initialTab !== 'usage' ? ' hidden' : ''}>
            <section class="history-panel container-history-panel" aria-label="Container resource history">
                <div class="chart-heading">
                    <span>Container activity <span class="chart-legend">CPU <span class="muted">/ RAM</span></span></span>
                    <div class="segmented chart-ranges" aria-label="History range">
                        <button type="button" data-range="300" aria-pressed="${startRange === 300}">5m</button>
                        <button type="button" data-range="900" aria-pressed="${startRange === 900}">15m</button>
                        <button type="button" data-range="3600" aria-pressed="${startRange === 3600}">1h</button>
                        <button type="button" data-range="86400" aria-pressed="${startRange === 86400}">24h</button>
                        <button type="button" data-range="604800" aria-pressed="${startRange === 604800}">7d</button>
                    </div>
                </div>
                <div class="chart-wrap">
                    <canvas id="containerHistory" role="img" aria-label="Container resource history"></canvas>
                    <div id="containerHistoryTooltip" class="history-tooltip" hidden></div>
                </div>
                <div class="chart-footer">
                    <span id="containerHistoryStatus">Collecting samples…</span>
                    <span id="containerHistoryMeta">Auto-scaled CPU / Slim RAM</span>
                </div>
            </section>
            <div class="drawer-section">
                <div class="flex items-center justify-between mb-3">
                    <span class="drawer-section-title"><i class="fa-solid fa-gauge-high text-indigo-400"></i> Status &amp; Performance</span>
                    <button data-action="logs" data-value="${escapeHtml(name)}" class="drawer-btn-logs"><i class="fa-solid fa-terminal text-cyan-400"></i> Logs</button>
                </div>
                <div class="drawer-grid-4">
                    <div class="drawer-stat-box">
                        <div class="drawer-stat-label">Exit Code</div>
                        <div id="drawerExitCode" class="drawer-stat-value">${c && isStopped(c) ? 'Checking…' : '0'}</div>
                    </div>
                    <div class="drawer-stat-box">
                        <div class="drawer-stat-label">Restarts</div>
                        <div id="drawerRestarts" class="drawer-stat-value">Checking…</div>
                    </div>
                    <div class="drawer-stat-box">
                        <div class="drawer-stat-label">CPU</div>
                        <div class="drawer-stat-value">${escapeHtml(cpuStr)}</div>
                    </div>
                    <div class="drawer-stat-box">
                        <div class="drawer-stat-label">RAM</div>
                        <div class="drawer-stat-value">${escapeHtml(ramStr)}</div>
                    </div>
                </div>
                <div class="mt-2 text-xs font-mono text-slate-400">
                    <span>OOM killed: <strong id="drawerOomKilled" class="text-slate-300">Checking…</strong></span>
                </div>
            </div>

            <div class="drawer-section">
                <div class="drawer-section-title"><i class="fa-solid fa-box text-purple-400"></i> Image</div>
                <div class="flex items-center justify-between gap-2 p-2 bg-slate-950 rounded-lg border border-slate-800">
                    <code class="text-xs font-mono text-purple-300 break-all select-all">${escapeHtml(formattedImage)}</code>
                    <button data-action="copy" data-value="${escapeHtml(formattedImage)}" class="text-xs px-2.5 py-1 rounded bg-slate-800 hover:bg-slate-700 text-slate-300 border border-slate-700/60 shrink-0">Copy</button>
                </div>
            </div>
        </div>

        <div id="drawerTabDetails" class="space-y-3"${initialTab !== 'details' ? ' hidden' : ''}>
            <div class="drawer-section">
                <div class="drawer-section-title"><i class="fa-solid fa-box text-purple-400"></i> Image</div>
                <div class="flex items-center justify-between gap-2 p-2 bg-slate-950 rounded-lg border border-slate-800">
                    <code class="text-xs font-mono text-purple-300 break-all select-all">${escapeHtml(formattedImage)}</code>
                    <button data-action="copy" data-value="${escapeHtml(formattedImage)}" class="text-xs px-2.5 py-1 rounded bg-slate-800 hover:bg-slate-700 text-slate-300 border border-slate-700/60 shrink-0">Copy</button>
                </div>
            </div>

            <div class="drawer-section">
                <div class="drawer-section-title"><i class="fa-solid fa-network-wired text-cyan-400"></i> Published Ports</div>
                <div class="flex flex-wrap gap-1.5">${portsHtml}</div>
            </div>

            <div class="drawer-section">
                <div class="drawer-section-title"><i class="fa-solid fa-arrow-right-arrow-left text-emerald-400"></i> Network I/O</div>
                <div class="flex items-center gap-4 text-xs font-mono text-slate-300 p-2 bg-slate-950 rounded-lg border border-slate-800">
                    <span><i class="fa-solid fa-arrow-down text-emerald-400"></i> Received: <strong>${escapeHtml(netRx)}</strong></span>
                    <span><i class="fa-solid fa-arrow-up text-cyan-400"></i> Transmitted: <strong>${escapeHtml(netTx)}</strong></span>
                </div>
                <div id="drawerNetworks" class="mt-2 space-y-1 text-xs font-mono text-slate-400">
                    <p class="text-[11px] text-slate-500">Inspecting networks…</p>
                </div>
            </div>

            <div class="drawer-section">
                <div class="drawer-section-title"><i class="fa-solid fa-folder-tree text-amber-400"></i> Mounts &amp; Volumes</div>
                <div id="drawerMounts" class="space-y-1.5">
                    <p class="text-[11px] text-slate-500">Inspecting mounts…</p>
                </div>
            </div>
        </div>

        <div id="drawerTabLogs" class="space-y-3"${initialTab !== 'logs' ? ' hidden' : ''}>
            <div class="flex flex-wrap gap-2 mb-3">
                <input id="logSearch" type="search" placeholder="Search log lines" aria-label="Search log lines" class="bg-slate-950 border border-slate-700 rounded px-3 py-1 text-sm">
                <button data-action="log-pause" id="logPause" class="text-xs px-3 py-1 rounded bg-slate-800">Pause</button>
                <label class="text-xs flex items-center gap-1"><input id="logTimestamps" type="checkbox" checked> Timestamps</label>
                <button data-action="copy-logs" class="text-xs px-3 py-1 rounded bg-slate-800">Copy</button>
                <button data-action="log-download" class="text-xs px-3 py-1 rounded bg-slate-800">Download</button>
                <span id="logStatus" class="text-xs text-slate-400" role="status">Loading…</span>
            </div>
            <pre id="logText" class="bg-slate-950 p-4 rounded-xl border border-slate-800 text-slate-300 font-mono text-xs whitespace-pre-wrap break-all max-h-[55vh] overflow-y-auto select-text"></pre>
        </div>
    `;

    openModal(title, subtitle, initialContent, 'fa-cube text-indigo-400', () => inspectContainer(name, activeDrawerTab, containerChart?.range || startRange));

    const tabsBar = document.getElementById('drawerTabs');
    if (tabsBar) {
        tabsBar.hidden = false;
        tabsBar.classList.remove('hidden');
        tabsBar.querySelectorAll('.drawer-tab-btn').forEach(btn => {
            btn.setAttribute('aria-selected', btn.dataset.drawerTab === initialTab ? 'true' : 'false');
        });
    }

    const canvas = document.getElementById('containerHistory');
    const tooltip = document.getElementById('containerHistoryTooltip');
    const status = document.getElementById('containerHistoryStatus');
    const containerPanel = document.getElementById('drawerTabUsage');
    if (canvas && tooltip && status) {
        containerChart = new HistoryChart(canvas, tooltip, status, {
            type: 'container',
            name: rawName,
            range: startRange,
            panel: containerPanel
        });
    }

    logState = { name: rawName, paused: false, text: '' };
    document.getElementById('logSearch')?.addEventListener('input', renderLogs);
    document.getElementById('logTimestamps')?.addEventListener('change', () => refreshLogs());

    if (initialTab === 'usage') {
        containerChart?.start();
    } else if (initialTab === 'logs') {
        refreshLogs();
    }

    const generation = modalGeneration;
    try {
        const res = await fetch(`/api/inspect?name=${encodeURIComponent(name)}`);
        if (!res.ok) throw new Error('Could not fetch inspection data');
        const data = escapedView(await res.json());
        if (generation !== modalGeneration) return;

        const state = data.State || {};
        const mounts = data.Mounts || [];
        const net = (data.NetworkSettings && data.NetworkSettings.Networks) ? data.NetworkSettings.Networks : {};

        const exitEl = document.getElementById('drawerExitCode');
        if (exitEl) exitEl.textContent = state.ExitCode ?? '—';

        const restartEl = document.getElementById('drawerRestarts');
        if (restartEl) restartEl.textContent = data.RestartCount ?? 0;

        const oomEl = document.getElementById('drawerOomKilled');
        if (oomEl) oomEl.textContent = state.OOMKilled ? 'Yes' : 'No';

        const netEl = document.getElementById('drawerNetworks');
        if (netEl) {
            const netKeys = Object.keys(net);
            netEl.innerHTML = netKeys.length ? netKeys.map(k => `
                <div class="flex items-center justify-between p-1.5 bg-slate-900 rounded border border-slate-800 text-[11px]">
                    <span class="text-slate-300 font-semibold">${escapeHtml(k)}</span>
                    <span class="text-cyan-400">IP: ${net[k].IPAddress || 'None'}</span>
                </div>
            `).join('') : '<p class="text-[11px] text-slate-500">No networks attached</p>';
        }

        const mountsEl = document.getElementById('drawerMounts');
        if (mountsEl) {
            mountsEl.innerHTML = mounts.length ? mounts.map(m => `
                <div class="p-2 bg-slate-950 rounded border border-slate-800 text-xs font-mono">
                    <div class="flex items-center justify-between text-[10px] text-slate-400 mb-0.5">
                        <span class="uppercase font-bold text-indigo-400">${escapeHtml(m.Type || 'mount')}</span>
                        <span>${m.RW ? 'Read-Write' : 'Read-Only'}</span>
                    </div>
                    <div class="text-slate-300 truncate" title="${escapeHtml(m.Source)}">${escapeHtml(m.Source)}</div>
                    <div class="text-cyan-400 truncate" title="${escapeHtml(m.Destination)}">&rarr; ${escapeHtml(m.Destination)}</div>
                </div>
            `).join('') : '<p class="text-[11px] text-slate-500">No mounts found</p>';
        }
    } catch (err) {
        if (generation !== modalGeneration) return;
        const exitEl = document.getElementById('drawerExitCode');
        if (exitEl) exitEl.textContent = '—';
        const restartEl = document.getElementById('drawerRestarts');
        if (restartEl) restartEl.textContent = '—';
    }
}

let logTimer = null;
let logAbort = null;
let logGeneration = 0;
let logState = null;
async function viewLogs(name) {
    return inspectContainer(name, 'logs');
}
function renderLogs() {
    if (!logState || !document.getElementById('logText')) return;
    const query = document.getElementById('logSearch').value.toLowerCase();
    const pre = document.getElementById('logText');
    const follow = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
    pre.textContent = logState.text.split('\n').filter(line => !query || line.toLowerCase().includes(query)).join('\n') || 'No matching log output';
    if (follow) pre.scrollTop = pre.scrollHeight;
}
async function refreshLogs() {
    if (!logState || document.hidden) return;
    clearTimeout(logTimer);
    if (logAbort) logAbort.abort();
    logAbort = new AbortController();
    const generation = ++logGeneration;
    const state = logState;
    try {
        const timestamps = document.getElementById('logTimestamps').checked ? 1 : 0;
        const res = await fetch(`/api/logs?name=${encodeURIComponent(state.name)}&tail=100&timestamps=${timestamps}`, {signal: logAbort.signal});
        if (!res.ok) throw new Error('Logs unavailable');
        const text = await res.text();
        if (generation !== logGeneration || logState !== state) return;
        state.text = text;
        renderLogs();
        document.getElementById('logStatus').textContent = 'Sampled ' + new Date().toLocaleTimeString();
    } catch (error) {
        if (error.name !== 'AbortError' && logState === state && generation === logGeneration) document.getElementById('logStatus').textContent = 'Logs unavailable';
    } finally {
        if (logState === state && generation === logGeneration && !state.paused && !document.hidden) logTimer = setTimeout(refreshLogs, 3000);
    }
}
function stopLogs() {
    clearTimeout(logTimer);
    if (logAbort) logAbort.abort();
    logGeneration++;
    logState = null;
}
function downloadLogs() {
    if (!logState) return;
    const url = URL.createObjectURL(new Blob([logState.text], {type:'text/plain;charset=utf-8'}));
    const link = document.createElement('a');
    link.href = url;
    link.download = logState.name + '.log';
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function inspectStackHistory(stackName, initialRange = 86400) {
    const validRanges = [300, 900, 3600, 86400, 604800];
    const startRange = validRanges.includes(Number(initialRange)) ? Number(initialRange) : 86400;
    const view = dashboardData();
    const stackObj = view?.stacks?.[stackName] || Object.values(view?.stacks || {}).find(s => s.name.toLowerCase() === String(stackName).toLowerCase());
    const containerNames = stackObj?.containers?.map(c => c.name) || [];
    const rawStackName = stackObj?.rawName || stackName;

    const content = `
        <div id="stackModalPanel" class="drawer-stack">
            <section class="history-panel stack-history-panel" aria-label="${escapeHtml(stackName)} resource history">
                <div class="chart-heading">
                    <span>${escapeHtml(capitalize(stackName))} activity <span class="chart-legend">CPU <span class="muted">/ RAM (stacked)</span></span></span>
                    <div class="segmented chart-ranges" aria-label="History range">
                        <button type="button" data-range="300" aria-pressed="${startRange === 300}">5m</button>
                        <button type="button" data-range="900" aria-pressed="${startRange === 900}">15m</button>
                        <button type="button" data-range="3600" aria-pressed="${startRange === 3600}">1h</button>
                        <button type="button" data-range="86400" aria-pressed="${startRange === 86400}">24h</button>
                        <button type="button" data-range="604800" aria-pressed="${startRange === 604800}">7d</button>
                    </div>
                </div>
                <div class="chart-wrap">
                    <canvas id="stackModalCanvas" role="img" aria-label="${escapeHtml(stackName)} resource history"></canvas>
                    <div id="stackModalTooltip" class="history-tooltip" hidden></div>
                </div>
                <div class="chart-footer">
                    <span id="stackModalStatus">Collecting samples…</span>
                    <span>Per-container stacked area</span>
                </div>
            </section>
            ${containerNames.length ? `
            <div class="drawer-section">
                <div class="drawer-section-title">Containers in stack (${containerNames.length})</div>
                <div class="drawer-flags-wrap">
                    ${containerNames.map(cn => `<button type="button" class="drawer-mini-btn" data-action="inspect" data-value="${escapeHtml(cn)}">${escapeHtml(capitalize(cn))}</button>`).join('')}
                </div>
            </div>` : ''}
        </div>
    `;
    openModal(
        capitalize(stackName),
        `${containerNames.length ? containerNames.length + (containerNames.length === 1 ? ' container' : ' containers') : 'Stack'} · Historical resource trend`,
        content,
        '',
        () => inspectStackHistory(stackName, containerChart?.range || startRange)
    );
    const canvas = document.getElementById('stackModalCanvas');
    const tooltip = document.getElementById('stackModalTooltip');
    const status = document.getElementById('stackModalStatus');
    const panel = document.getElementById('stackModalPanel');
    if (canvas && tooltip && status) {
        containerChart = new HistoryChart(canvas, tooltip, status, {
            type: 'stack',
            name: stackName,
            rawName: rawStackName,
            containers: containerNames,
            range: startRange,
            panel
        });
        containerChart.start();
    }
}

function openModal(title, subtitle, content, iconClass, onRefresh, showReload = true) {
    containerChart?.destroy();
    containerChart = null;
    stopLogs();
    modalGeneration++;
    const tabs = document.getElementById('drawerTabs');
    if (tabs) {
        tabs.hidden = true;
        tabs.classList.add('hidden');
    }
    if (document.getElementById('modalOverlay').classList.contains('hidden')) modalPreviousFocus = document.activeElement;
    document.getElementById('modalTitle').textContent = title;
    document.getElementById('modalSubtitle').textContent = subtitle;
    document.getElementById('modalContent').innerHTML = content;
    document.getElementById('modalIcon').className = `w-10 h-10 rounded-xl bg-indigo-500/20 flex items-center justify-center shrink-0 ${iconClass}`;
    const actionBtn = document.getElementById('modalActionBtn');
    if (actionBtn) {
        actionBtn.hidden = !showReload;
        actionBtn.onclick = showReload ? onRefresh : null;
    }
    document.getElementById('modalOverlay').classList.remove('hidden');
    document.querySelector('[data-action=close]').focus();
}

function closeModal() {
    containerChart?.destroy();
    containerChart = null;
    stopLogs();
    const tabs = document.getElementById('drawerTabs');
    if (tabs) {
        tabs.hidden = true;
        tabs.classList.add('hidden');
    }
    modalGeneration++;
    modalPreviousFocus?.focus();
    document.getElementById('modalOverlay').classList.add('hidden');
    document.getElementById('modalContent').innerHTML = '';
    checkAutoResort();
}

let activeMainView = 'live';
let historyTimelineChart = null;
let historyFetchSeq = 0;

let statsModalState = {
    groupBy: 'stack',
    range: 86400,
    sort: 'cpu',
    query: '',
    data: null,
    loading: false,
    expandedLogs: new Set(),
    logTimers: new Map(),
    logAborts: new Map()
};

function switchMainView(viewName) {
    const target = viewName === 'history' ? 'history' : 'live';
    activeMainView = target;
    const liveEl = document.getElementById('liveView');
    const histEl = document.getElementById('historyView');
    const navLive = document.getElementById('navLive');
    const navHist = document.getElementById('navHistory');
    if (liveEl) liveEl.hidden = target !== 'live';
    if (histEl) histEl.hidden = target !== 'history';
    if (navLive) navLive.setAttribute('aria-pressed', target === 'live' ? 'true' : 'false');
    if (navHist) navHist.setAttribute('aria-pressed', target === 'history' ? 'true' : 'false');

    if (target === 'history') {
        historyChart?.stop();
        fetchAndRenderStats();
    } else {
        stopAllInlineLogs();
        historyTimelineChart?.destroy();
        historyTimelineChart = null;
        if (autoRefresh) historyChart?.start();
        else historyChart?.draw(1);
    }
}

function stopAllInlineLogs() {
    for (const timer of statsModalState.logTimers.values()) {
        clearTimeout(timer);
    }
    statsModalState.logTimers.clear();
    for (const abort of statsModalState.logAborts.values()) {
        abort.abort();
    }
    statsModalState.logAborts.clear();
}

function stopInlineLogs(name) {
    if (statsModalState.logTimers.has(name)) {
        clearTimeout(statsModalState.logTimers.get(name));
        statsModalState.logTimers.delete(name);
    }
    if (statsModalState.logAborts.has(name)) {
        statsModalState.logAborts.get(name).abort();
        statsModalState.logAborts.delete(name);
    }
}

async function refreshInlineLogs(name) {
    if (!statsModalState.expandedLogs.has(name) || document.hidden) return;
    stopInlineLogs(name);
    const abort = new AbortController();
    statsModalState.logAborts.set(name, abort);
    const safeId = name.replace(/[^a-zA-Z0-9_-]/g, '_');
    const pre = document.getElementById(`statsLogText-${safeId}`);
    const status = document.getElementById(`statsLogStatus-${safeId}`);
    const tsInput = document.getElementById(`statsLogTs-${safeId}`);
    const timestamps = tsInput && tsInput.checked ? 1 : 0;

    try {
        const res = await fetch(`/api/logs?name=${encodeURIComponent(name)}&tail=100&timestamps=${timestamps}`, { signal: abort.signal });
        if (!res.ok) throw new Error('Logs unavailable');
        const text = await res.text();
        if (!statsModalState.expandedLogs.has(name)) return;
        if (pre) {
            const searchInput = document.getElementById(`statsLogSearch-${safeId}`);
            const query = searchInput ? searchInput.value.toLowerCase() : '';
            const follow = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
            pre.textContent = text.split('\n').filter(line => !query || line.toLowerCase().includes(query)).join('\n') || 'No matching log lines';
            if (follow) pre.scrollTop = pre.scrollHeight;
        }
        if (status) status.textContent = 'Updated ' + new Date().toLocaleTimeString();
    } catch (err) {
        if (err.name !== 'AbortError' && status) status.textContent = 'Logs unavailable';
    } finally {
        if (statsModalState.expandedLogs.has(name) && !document.hidden) {
            const timer = setTimeout(() => refreshInlineLogs(name), 3000);
            statsModalState.logTimers.set(name, timer);
        }
    }
}

function toggleInlineLogs(name) {
    const safeId = name.replace(/[^a-zA-Z0-9_-]/g, '_');
    const container = document.getElementById(`statsLogs-${safeId}`);
    if (!container) return;

    if (statsModalState.expandedLogs.has(name)) {
        statsModalState.expandedLogs.delete(name);
        stopInlineLogs(name);
        container.classList.add('hidden');
        const btn = document.querySelector(`[data-stats-action="toggle-logs"][data-container="${CSS.escape(name)}"]`);
        if (btn) btn.innerHTML = '<i class="fa-solid fa-terminal text-cyan-400"></i> Logs';
    } else {
        statsModalState.expandedLogs.add(name);
        container.classList.remove('hidden');
        const btn = document.querySelector(`[data-stats-action="toggle-logs"][data-container="${CSS.escape(name)}"]`);
        if (btn) btn.innerHTML = '<i class="fa-solid fa-chevron-up text-cyan-400"></i> Hide logs';

        const searchInput = document.getElementById(`statsLogSearch-${safeId}`);
        if (searchInput && !searchInput.dataset.bound) {
            searchInput.dataset.bound = 'true';
            searchInput.addEventListener('input', () => refreshInlineLogs(name));
        }
        const tsInput = document.getElementById(`statsLogTs-${safeId}`);
        if (tsInput && !tsInput.dataset.bound) {
            tsInput.dataset.bound = 'true';
            tsInput.addEventListener('change', () => refreshInlineLogs(name));
        }
        refreshInlineLogs(name);
    }
}

function renderStatsView() {
    const contentEl = document.getElementById('historyViewContent');
    if (!contentEl) return;
    const data = statsModalState.data;
    if (!data) return;

    const groups = [
        { id: 'stack', label: 'By Stack' },
        { id: 'container', label: 'By Container' }
    ];
    const ranges = [
        { sec: 3600, label: '1h' },
        { sec: 86400, label: '24h' },
        { sec: 604800, label: '7d' },
        { sec: 2592000, label: '30d' },
        { sec: 0, label: 'All' }
    ];
    const sorts = [
        { id: 'cpu', label: 'CPU' },
        { id: 'mem', label: 'RAM' },
        { id: 'gpu', label: 'GPU' },
        { id: 'combined', label: 'Combined' }
    ];

    const currentGroup = statsModalState.groupBy;
    const currentRange = statsModalState.range;
    const currentSort = statsModalState.sort;
    const allItems = data.items || data.containers || [];
    const hasAnyGpu = Boolean(data.has_gpu || allItems.some(x => x.has_gpu));
    const query = (statsModalState.query || '').trim().toLowerCase();
    const filtered = allItems.filter(c => {
        if (!query) return true;
        return (c.name || '').toLowerCase().includes(query) ||
               (c.stack || '').toLowerCase().includes(query) ||
               (c.service || '').toLowerCase().includes(query) ||
               (c.containers || []).some(n => n.toLowerCase().includes(query));
    });

    const topCpu = allItems.length ? [...allItems].sort((a, b) => b.avg_cpu - a.avg_cpu)[0] : null;
    const topMem = allItems.length ? [...allItems].sort((a, b) => b.avg_mem_bytes - a.avg_mem_bytes)[0] : null;
    const topGpu = allItems.filter(x => x.avg_gpu != null).sort((a, b) => (b.avg_gpu || 0) - (a.avg_gpu || 0))[0] || null;
    const topPeak = allItems.length ? [...allItems].sort((a, b) => b.max_cpu - a.max_cpu)[0] : null;

    const maxAvgCpu = Math.max(100, ...allItems.map(x => x.avg_cpu || 0));
    const maxAvgMem = Math.max(1, ...allItems.map(x => x.avg_mem_bytes || 0));
    const noun = currentGroup === 'stack' ? 'stacks' : 'containers';

    let html = `
    <div class="stats-view">
        <div class="stats-ctrl-bar">
            <div class="stats-ctrl-left">
                <div class="segmented" role="group" aria-label="Group by">
                    ${groups.map(g => `
                        <button type="button" class="qf-btn" data-stats-group="${g.id}" aria-pressed="${currentGroup === g.id ? 'true' : 'false'}">${g.label}</button>
                    `).join('')}
                </div>
                <div class="segmented" role="group" aria-label="Time range">
                    ${ranges.map(r => `
                        <button type="button" class="qf-btn" data-stats-range="${r.sec}" aria-pressed="${currentRange === r.sec ? 'true' : 'false'}">${r.label}</button>
                    `).join('')}
                </div>
                <div class="segmented" role="group" aria-label="Sort metric">
                    ${sorts.map(s => `
                        <button type="button" class="qf-btn" data-stats-sort="${s.id}" aria-pressed="${currentSort === s.id ? 'true' : 'false'}">${s.label}</button>
                    `).join('')}
                </div>
            </div>
            <input type="search" id="statsSearchInput" placeholder="Filter ${noun}…" aria-label="Filter ${noun}" class="stats-search-input" value="${escapeHtml(statsModalState.query)}">
        </div>

        <div class="stats-kpi-grid">
            <div class="stats-kpi-card kpi-cpu">
                <span class="stats-kpi-label">Top CPU (${escapeHtml(data.range_label || '')})</span>
                <span class="stats-kpi-value">${topCpu ? escapeHtml(capitalize(topCpu.name)) : '—'}</span>
                <span class="stats-kpi-sub">${topCpu ? `Avg ${topCpu.avg_cpu}% · Peak ${topCpu.max_cpu}%` : 'No data'}</span>
            </div>
            <div class="stats-kpi-card kpi-ram">
                <span class="stats-kpi-label">Top RAM (${escapeHtml(data.range_label || '')})</span>
                <span class="stats-kpi-value">${topMem ? escapeHtml(capitalize(topMem.name)) : '—'}</span>
                <span class="stats-kpi-sub">${topMem ? `Avg ${escapeHtml(topMem.avg_mem_formatted)} · Peak ${escapeHtml(topMem.max_mem_formatted)}` : 'No data'}</span>
            </div>
            ${topGpu ? `
            <div class="stats-kpi-card kpi-gpu">
                <span class="stats-kpi-label">Top GPU (${escapeHtml(data.range_label || '')})</span>
                <span class="stats-kpi-value">${escapeHtml(capitalize(topGpu.name))}</span>
                <span class="stats-kpi-sub">Avg ${topGpu.avg_gpu}% · Peak ${topGpu.max_gpu ?? topGpu.avg_gpu}% · VRAM ${escapeHtml(topGpu.max_vram_formatted || topGpu.avg_vram_formatted || '—')}</span>
            </div>` : `
            <div class="stats-kpi-card kpi-peak">
                <span class="stats-kpi-label">Highest CPU Spike</span>
                <span class="stats-kpi-value">${topPeak ? escapeHtml(capitalize(topPeak.name)) : '—'}</span>
                <span class="stats-kpi-sub">${topPeak ? `Peak ${topPeak.max_cpu}% · ${allItems.length} ${noun} tracked` : `${allItems.length} ${noun} tracked`}</span>
            </div>`}
        </div>

        <section class="history-panel history-ws-chart" aria-label="Host timeline for selected period">
            <div class="chart-heading">
                <span class="chart-title">Host timeline <span class="chart-legend"><span class="legend-cpu">CPU</span> <span class="muted">/</span> <span class="legend-ram">RAM</span>${hasAnyGpu ? ' <span class="muted">/</span> <span class="legend-gpu">GPU</span>' : ''}</span></span>
                <span class="muted">${escapeHtml(data.range_label || 'Selected period')}</span>
            </div>
            <div class="chart-wrap"><canvas id="historyTimelineCanvas" role="img" aria-label="Historical host CPU, RAM, and GPU usage"></canvas><div id="historyTimelineTooltip" class="history-tooltip" hidden></div></div>
            <div class="chart-footer"><span id="historyTimelineStatus">Loading historical trend…</span><span>${allItems.length} ${noun} recorded</span></div>
        </section>

        <div class="stats-list">
    `;

    if (!filtered.length) {
        html += `
            <div class="stats-empty">
                <p>No ${noun} found for the selected timeframe or search query.</p>
                <p class="muted">Select a different time range or clear the filter.</p>
            </div>
        `;
    } else {
        filtered.forEach((c, index) => {
            const rank = index + 1;
            const safeId = c.name.replace(/[^a-zA-Z0-9_-]/g, '_');
            const isStackRow = currentGroup === 'stack';
            const isLogsOpen = !isStackRow && statsModalState.expandedLogs.has(c.name);
            const cpuBarClass = c.avg_cpu >= 80 ? 'critical' : c.avg_cpu >= 50 ? 'warning' : 'bar-cpu';
            const cpuWidth = c.avg_cpu > 0 ? Math.max(2, Math.min(100, (c.avg_cpu / maxAvgCpu) * 100)) : 0;

            const memRef = !isStackRow && c.mem_limit_bytes > 0 ? c.mem_limit_bytes : maxAvgMem;
            const memWidth = c.avg_mem_bytes > 0 ? Math.max(2, Math.min(100, (c.avg_mem_bytes / memRef) * 100)) : 0;
            const showGpuCol = hasAnyGpu || c.has_gpu;
            const gpuWidth = c.avg_gpu != null && c.avg_gpu > 0 ? Math.max(2, Math.min(100, c.avg_gpu)) : 0;

            const containerCount = c.container_count || (c.containers ? c.containers.length : 0);
            const subPill = isStackRow
                ? `<span class="stats-stack-pill">${containerCount} ${containerCount === 1 ? 'container' : 'containers'}</span>`
                : (c.stack ? `<span class="stats-stack-pill">${escapeHtml(capitalize(c.stack))}</span>` : '');
            const membersSummary = isStackRow && c.containers && c.containers.length
                ? `<span class="stats-members-summary muted truncate" title="${escapeHtml(c.containers.join(', '))}">${escapeHtml(c.containers.slice(0, 4).join(', '))}${c.containers.length > 4 ? ` +${c.containers.length - 4}` : ''}</span>`
                : '';

            html += `
            <div class="stats-card">
                <div class="stats-card-header">
                    <div class="stats-card-left">
                        <span class="stats-rank-num ${rank === 1 ? 'stats-rank-1' : ''}">${rank}</span>
                        <span class="state-dot ${c.state === 'running' ? '' : 'inactive'}" title="${c.state === 'running' ? 'Running' : 'Stopped'}"></span>
                        <span class="stats-card-title">${escapeHtml(isStackRow ? capitalize(c.name) : c.name)}</span>
                        ${subPill}
                        <span class="stats-duration-pill">${escapeHtml(c.duration_formatted)} tracked</span>
                        ${membersSummary}
                    </div>
                    <div class="stats-card-actions">
                        ${!isStackRow ? `
                        <button type="button" data-stats-action="toggle-logs" data-container="${escapeHtml(c.name)}" class="stats-btn-logs" aria-label="Toggle logs for ${escapeHtml(c.name)}">
                            <i class="fa-solid ${isLogsOpen ? 'fa-chevron-up' : 'fa-terminal'}"></i> ${isLogsOpen ? 'Hide logs' : 'Logs'}
                        </button>` : ''}
                        <button type="button" data-stats-action="${isStackRow ? 'inspect-stack' : 'inspect'}" data-container="${escapeHtml(c.name)}" class="stats-btn-chart" aria-label="View history chart for ${escapeHtml(c.name)}">
                            <i class="fa-solid fa-chart-line"></i> Chart
                        </button>
                    </div>
                </div>

                <div class="stats-metrics-row ${showGpuCol ? 'stats-metrics-3' : ''}">
                    <div class="stats-metric-col">
                        <div class="stats-metric-top">
                            <span class="stats-metric-name">CPU</span>
                            <span class="stats-metric-numbers">
                                <strong>${c.avg_cpu}%</strong> <span class="muted">avg</span>
                                <span class="stats-sep">·</span>
                                <span class="muted">Peak</span> <strong>${c.max_cpu}%</strong>
                            </span>
                        </div>
                        <div class="thin-bar">
                            <span class="${cpuBarClass}" style="width: ${cpuWidth}%;"></span>
                        </div>
                    </div>

                    <div class="stats-metric-col">
                        <div class="stats-metric-top">
                            <span class="stats-metric-name">RAM</span>
                            <span class="stats-metric-numbers">
                                <strong>${escapeHtml(c.avg_mem_formatted)}</strong> <span class="muted">avg</span>
                                <span class="stats-sep">·</span>
                                <span class="muted">Peak</span> <strong>${escapeHtml(c.max_mem_formatted)}</strong>
                                ${!isStackRow && c.mem_limit_formatted && c.mem_limit_formatted !== '—' ? `<span class="stats-sep">·</span><span class="muted">Limit ${escapeHtml(c.mem_limit_formatted)}</span>` : ''}
                            </span>
                        </div>
                        <div class="thin-bar">
                            <span class="bar-mem" style="width: ${memWidth}%;"></span>
                        </div>
                    </div>

                    ${showGpuCol ? `
                    <div class="stats-metric-col">
                        <div class="stats-metric-top">
                            <span class="stats-metric-name">GPU</span>
                            <span class="stats-metric-numbers">
                                ${c.avg_gpu != null ? `<strong>${c.avg_gpu}%</strong> <span class="muted">avg</span><span class="stats-sep">·</span><span class="muted">Peak</span> <strong>${c.max_gpu ?? c.avg_gpu}%</strong>` : '<span class="muted">—</span>'}
                                ${c.avg_vram_formatted && c.avg_vram_formatted !== '—' ? `<span class="stats-sep">·</span><span class="muted">VRAM</span> <strong>${escapeHtml(c.max_vram_formatted || c.avg_vram_formatted)}</strong>` : ''}
                            </span>
                        </div>
                        <div class="thin-bar">
                            <span class="bar-gpu" style="width: ${gpuWidth}%;"></span>
                        </div>
                    </div>` : ''}
                </div>

                ${!isStackRow ? `
                <div id="statsLogs-${safeId}" class="stats-inline-logs ${isLogsOpen ? '' : 'hidden'}">
                    <div class="stats-inline-logs-header">
                        <div class="stats-inline-logs-controls">
                            <input type="search" id="statsLogSearch-${safeId}" placeholder="Filter logs…" class="drawer-input-sm">
                            <label class="stats-inline-ts"><input type="checkbox" id="statsLogTs-${safeId}" checked> Timestamps</label>
                            <span id="statsLogStatus-${safeId}" class="muted">Fetching logs…</span>
                        </div>
                        <div class="stats-inline-logs-controls">
                            <button type="button" data-stats-action="copy-inline-logs" data-container="${escapeHtml(c.name)}" class="drawer-mini-btn">Copy</button>
                            <button type="button" data-stats-action="download-inline-logs" data-container="${escapeHtml(c.name)}" class="drawer-mini-btn">Download</button>
                            <button type="button" data-stats-action="open-full-logs" data-container="${escapeHtml(c.name)}" class="drawer-mini-btn accent">Full view ↗</button>
                        </div>
                    </div>
                    <pre id="statsLogText-${safeId}" class="stats-inline-logs-pre">Fetching logs output…</pre>
                </div>` : ''}
            </div>
            `;
        });
    }

    html += `
        </div>
    </div>
    `;

    contentEl.innerHTML = html;

    const tlCanvas = document.getElementById('historyTimelineCanvas');
    const tlTooltip = document.getElementById('historyTimelineTooltip');
    const tlStatus = document.getElementById('historyTimelineStatus');
    if (tlCanvas && tlTooltip && tlStatus) {
        historyTimelineChart?.destroy();
        const chartRange = currentRange === 0 ? 2592000 : Math.max(3600, currentRange);
        historyTimelineChart = new HistoryChart(tlCanvas, tlTooltip, tlStatus, {
            type: 'host',
            range: chartRange
        });
        historyTimelineChart.fetch();
    }

    const searchInput = document.getElementById('statsSearchInput');
    if (searchInput) {
        searchInput.addEventListener('input', () => {
            statsModalState.query = searchInput.value;
            renderStatsView();
            const freshInput = document.getElementById('statsSearchInput');
            if (freshInput) {
                freshInput.focus();
                freshInput.setSelectionRange(freshInput.value.length, freshInput.value.length);
            }
        });
    }

    for (const cName of statsModalState.expandedLogs) {
        refreshInlineLogs(cName);
    }
}

function fallbackTopStats() {
    const data = (typeof dashboardData === 'function' ? dashboardData() : latestData) || latestData;
    const isStack = statsModalState.groupBy === 'stack';
    const items = [];
    if (data && data.stacks) {
        if (isStack) {
            for (const stack of Object.values(data.stacks)) {
                const cpu = Number((stack.total_cpu || 0).toFixed(1));
                const mem = Number(stack.total_mem_bytes || 0);
                items.push({
                    name: stack.name,
                    stack: stack.name,
                    state: (stack.containers || []).some(isRunning) ? 'running' : 'exited',
                    avg_cpu: cpu, max_cpu: cpu,
                    avg_mem_bytes: mem, avg_mem_formatted: formatMemBytes(mem),
                    max_mem_bytes: mem, max_mem_formatted: formatMemBytes(mem),
                    container_count: (stack.containers || []).length,
                    containers: (stack.containers || []).map(c => c.name),
                    has_gpu: false, avg_gpu: null, max_gpu: null,
                    duration_formatted: 'Live'
                });
            }
        } else {
            for (const stack of Object.values(data.stacks)) {
                for (const c of (stack.containers || [])) {
                    const mem = Number(c.mem_used_bytes || 0);
                    const cpu = Number(c.cpu_perc || 0);
                    items.push({
                        name: c.name,
                        stack: c.stack || stack.name || 'Standalone',
                        service: c.service || '',
                        state: c.state || 'running',
                        avg_cpu: cpu, max_cpu: cpu,
                        avg_mem_bytes: mem, avg_mem_formatted: formatMemBytes(mem),
                        max_mem_bytes: mem, max_mem_formatted: formatMemBytes(mem),
                        has_gpu: Boolean(c.gpu_stats_available),
                        avg_gpu: c.gpu_perc ?? null, max_gpu: c.gpu_perc ?? null,
                        avg_vram_formatted: c.gpu_memory_bytes != null ? formatMemBytes(c.gpu_memory_bytes) : '—',
                        max_vram_formatted: c.gpu_memory_bytes != null ? formatMemBytes(c.gpu_memory_bytes) : '—',
                        samples: 1,
                        duration_formatted: 'Live'
                    });
                }
            }
        }
    }
    const sort = statsModalState.sort;
    if (sort === 'mem') {
        items.sort((a, b) => b.avg_mem_bytes - a.avg_mem_bytes);
    } else if (sort === 'gpu') {
        items.sort((a, b) => (b.avg_gpu ?? -1) - (a.avg_gpu ?? -1) || b.avg_cpu - a.avg_cpu);
    } else if (sort === 'combined') {
        items.sort((a, b) => (b.avg_cpu + (b.avg_mem_bytes / (1024 * 1024 * 100))) - (a.avg_cpu + (a.avg_mem_bytes / (1024 * 1024 * 100))));
    } else {
        items.sort((a, b) => b.avg_cpu - a.avg_cpu);
    }
    const rangeLabels = { 3600: '1 hour', 86400: '24 hours', 604800: '7 days', 2592000: '30 days', 0: 'All time' };
    return {
        group_by: statsModalState.groupBy,
        range_seconds: statsModalState.range,
        range_label: rangeLabels[statsModalState.range] || 'Live',
        sort,
        has_gpu: items.some(x => x.has_gpu),
        items: items.slice(0, 50),
        containers: items.slice(0, 50)
    };
}

async function fetchAndRenderStats() {
    stopAllInlineLogs();
    statsModalState.loading = true;
    const contentEl = document.getElementById('historyViewContent');
    if (contentEl && !statsModalState.data) {
        contentEl.innerHTML = '<div class="stats-empty"><p>Loading historical statistics…</p></div>';
    }
    const seq = ++historyFetchSeq;
    try {
        const qs = `range=${statsModalState.range}&sort=${statsModalState.sort}&group_by=${statsModalState.groupBy}&limit=50`;
        let res = await fetch(`/api/stats/top?${qs}`);
        if (!res.ok) res = await fetch(`/api/history/top?${qs}`);
        if (!res.ok) throw new Error('Could not fetch top statistics');
        const data = await res.json();
        if (seq !== historyFetchSeq || activeMainView !== 'history') return;
        statsModalState.data = data;
        renderStatsView();
    } catch (err) {
        if (seq !== historyFetchSeq || activeMainView !== 'history') return;
        const fallback = fallbackTopStats();
        if (fallback.items && fallback.items.length > 0) {
            statsModalState.data = fallback;
            renderStatsView();
            return;
        }
        if (contentEl) {
            contentEl.innerHTML = `
                <div class="stats-empty">
                    <p>Could not load resource statistics</p>
                    <p class="muted">Check Dockpit backend connectivity and retry.</p>
                    <button type="button" data-stats-action="reload" class="drawer-action-btn" style="margin-top:10px">Retry</button>
                </div>
            `;
        }
    } finally {
        statsModalState.loading = false;
    }
}

function openResourceStats(range = 86400, sort = 'cpu', groupBy = 'stack') {
    statsModalState.range = range;
    statsModalState.sort = sort;
    statsModalState.groupBy = groupBy;
    statsModalState.query = '';
    statsModalState.expandedLogs.clear();
    switchMainView('history');
}


window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeModal();
});

function portUrl(port) {
    const url = new URL(location.href);
    url.port = port;
    url.pathname = '/'; url.search = ''; url.hash = '';
    return url.href;
}
function renderIssues(data) {
    const rows = Object.values(data.stacks || {}).flatMap(stack => stack.containers || []);
    const issuesCount = rows.filter(needsAttention).length;
    const runningCount = rows.filter(isRunning).length;
    const stoppedCount = rows.filter(isStopped).length;
    const allCount = rows.length;

    const summary = document.getElementById('issuesSummary');
    summary.textContent = issuesCount ? `${issuesCount} ${issuesCount === 1 ? 'needs' : 'need'} attention` : 'No active issues';
    summary.classList.toggle('attention', issuesCount > 0);
    summary.dataset.value = issuesCount ? 'issues' : 'all';

    const countAllEl = document.getElementById('count-all');
    if (countAllEl) countAllEl.textContent = allCount;

    // Hide stopped segments whose count is 0
    const stoppedBtn = document.getElementById('qf-stopped');
    if (stoppedBtn) {
        if (stoppedCount === 0) {
            stoppedBtn.hidden = true;
            if (activeQuickFilter === 'stopped') setQuickFilter('all');
        } else {
            stoppedBtn.hidden = false;
            stoppedBtn.textContent = `Stopped (${stoppedCount})`;
        }
    }

    // Hide issues segments whose count is 0
    const issuesBtn = document.getElementById('qf-issues');
    if (issuesBtn) {
        if (issuesCount === 0) {
            issuesBtn.hidden = true;
            if (activeQuickFilter === 'issues') setQuickFilter('all');
        } else {
            issuesBtn.hidden = false;
            issuesBtn.textContent = `Needs attention (${issuesCount})`;
        }
    }

    // Show Running only when it differs from All
    const runningBtn = document.getElementById('qf-running');
    if (runningBtn) {
        if (runningCount === allCount || runningCount === 0) {
            runningBtn.hidden = true;
            if (activeQuickFilter === 'running') setQuickFilter('all');
        } else {
            runningBtn.hidden = false;
            runningBtn.textContent = `Running (${runningCount})`;
        }
    }
}
function relativeTime(timestamp) {
    return timestamp ? `${Math.max(0, Math.floor(Date.now() / 1000 - timestamp))}s ago` : 'No sample yet';
}
function updateSystemIndicator(data, failed = false) {
    const age = data?.timestamp ? Math.max(0, Math.floor(Date.now()/1000 - data.timestamp)) : null;
    const stale = !data || data.stale || age === null || age > (data.stale_after || 30);
    const error = failed || Boolean(data?.last_error);
    document.getElementById('statusText').textContent = error ? 'Poll failed' : stale ? `Stale · ${age ?? '—'}s ago` : `Live · ${age}s`;
    document.getElementById('liveDot').className = `state-dot ${error ? 'critical' : stale ? 'warning' : ''}`;
    const warning = document.getElementById('dataWarning');
    warning.textContent = error ? 'Polling failed · Check system status' : 'Data is stale · Check system status';
    warning.classList.toggle('hidden', !error && !stale);
}
const historyChart = new HostHistoryChart(document.getElementById('hostHistory'), document.getElementById('historyTooltip'), document.getElementById('historyStatus'));
document.querySelectorAll('.history-panel:not(.container-history-panel):not(.stack-history-panel) [data-range]').forEach(button => button.addEventListener('click', () => historyChart.setRange(Number(button.dataset.range))));

const drawerTabsEl = document.getElementById('drawerTabs');
if (drawerTabsEl) {
    drawerTabsEl.addEventListener('click', event => {
        const btn = event.target.closest('[data-drawer-tab]');
        if (btn) switchDrawerTab(btn.dataset.drawerTab);
    });
}

async function showDiagnostics() {
    openModal('System status', 'Docker connectivity, measurement availability and polling cost', '<div id="diagnosticsPanel">Loading…</div>', 'fa-circle-info', showDiagnostics);
    const generation = modalGeneration;
    try {
        const res = await fetch('/api/diagnostics');
        if (!res.ok) throw new Error();
        const data = await res.json();
        if (generation !== modalGeneration) return;
        const row = (title, ok, detail) => `<div class="diagnostic-row"><span class="${ok ? 'check-ok' : 'check-fail'}">${ok ? '✓' : '✗'}</span><div><strong>${escapeHtml(title)}</strong><p class="muted">${escapeHtml(detail)}</p></div></div>`;
        let content = row('Docker connection', data.docker.ok, `${data.backend || 'No backend'} · Socket ${data.socket_exists ? data.socket_accessible ? 'accessible' : 'not accessible' : 'missing'}. ${data.docker.reason} ${data.docker.hint}`);
        content += row('Data freshness', data.freshness.ok, `Docker ${relativeTime(data.last_success)} · Host ${relativeTime(data.host_last_sample)} · Polling every ${data.poll_interval}s. ${data.freshness.reason} ${data.freshness.hint}`);
        for (const [key, measurement] of Object.entries(data.measurements)) content += row(key, measurement.ok, `${measurement.reason} ${measurement.hint}`);
        content += `<div class="diagnostic-facts"><div>Poll duration <span>${data.poll_timing.last_ms?.toFixed(1) ?? '—'} ms last / ${data.poll_timing.average_ms?.toFixed(1) ?? '—'} ms average</span></div><div>Dockpit cost <span>${data.process.cpu_pct?.toFixed(2) ?? '—'}% CPU · ${data.process.ram_bytes == null ? 'Unavailable' : formatBytesNoDec(data.process.ram_bytes)} RAM</span></div><div>Containers <span>${data.hidden_containers} hidden / ${data.total_containers} total</span></div><div>History buffer <span>${data.history.size} / ${data.history.capacity} samples</span></div></div>`;
        if (data.last_error) content += row('Last error', false, `${data.last_error} ${data.last_error_hint}`);
        content += '<details class="raw-details"><summary>Raw</summary><button data-action="copy-diagnostics">Copy</button><pre id="diagnosticsText"></pre></details>';
        document.getElementById('diagnosticsPanel').innerHTML = content;
        document.getElementById('diagnosticsText').textContent = JSON.stringify(data, null, 2);
    } catch {
        if (generation === modalGeneration) document.getElementById('diagnosticsPanel').textContent = 'System status unavailable. Check the Dockpit backend connection and reload.';
    }
}
document.addEventListener('click', event => {
    const statsGroupBtn = event.target.closest('[data-stats-group]');
    if (statsGroupBtn) {
        statsModalState.groupBy = statsGroupBtn.dataset.statsGroup;
        fetchAndRenderStats();
        return;
    }
    const statsRangeBtn = event.target.closest('[data-stats-range]');
    if (statsRangeBtn) {
        statsModalState.range = Number(statsRangeBtn.dataset.statsRange);
        fetchAndRenderStats();
        return;
    }
    const statsSortBtn = event.target.closest('[data-stats-sort]');
    if (statsSortBtn) {
        statsModalState.sort = statsSortBtn.dataset.statsSort;
        fetchAndRenderStats();
        return;
    }
    const statsActionBtn = event.target.closest('[data-stats-action]');
    if (statsActionBtn) {
        const action = statsActionBtn.dataset.statsAction;
        const container = statsActionBtn.dataset.container;
        const chartRange = statsModalState.range === 0 ? 604800 : Math.min(604800, Math.max(3600, statsModalState.range));
        if (action === 'reload') {
            fetchAndRenderStats();
        } else if (action === 'toggle-logs') {
            toggleInlineLogs(container);
        } else if (action === 'inspect') {
            inspectContainer(container, 'usage', chartRange);
        } else if (action === 'inspect-stack') {
            inspectStackHistory(container, chartRange);
        } else if (action === 'open-full-logs') {
            inspectContainer(container, 'logs');
        } else if (action === 'copy-inline-logs') {
            const safeId = container.replace(/[^a-zA-Z0-9_-]/g, '_');
            const pre = document.getElementById(`statsLogText-${safeId}`);
            if (pre) copyText(pre.textContent, statsActionBtn);
        } else if (action === 'download-inline-logs') {
            const safeId = container.replace(/[^a-zA-Z0-9_-]/g, '_');
            const pre = document.getElementById(`statsLogText-${safeId}`);
            if (pre) {
                const url = URL.createObjectURL(new Blob([pre.textContent], {type:'text/plain;charset=utf-8'}));
                const link = document.createElement('a');
                link.href = url;
                link.download = container + '.log';
                link.click();
                setTimeout(() => URL.revokeObjectURL(url), 1000);
            }
        }
        return;
    }

    const button = event.target.closest('[data-action]');
    if (!button || event.target.closest('a')) return;
    const value = button.dataset.value;
    const actions = {
        close: closeModal, refresh: () => { fetchStats(true); if (activeMainView === 'history') fetchAndRenderStats(); }, auto: toggleAutoRefresh,
        view: () => switchMainView(value),
        expand: () => toggleExpandAll(!Object.keys(dashboardData()?.stacks || {}).every(key => expandedStacks.has(key))), stack: () => toggleStack(value),
        card: () => openTopCardModal(value), filter: () => setQuickFilter(value),
        inspect: () => inspectContainer(value), logs: () => viewLogs(value),
        'stack-usage': () => toggleStackUsage(value),
        'resource-stats': () => openResourceStats(),
        copy: () => copyText(value, button), 'copy-logs': () => copyText(document.getElementById('logText')?.textContent, button),
        organize: () => organizeStacks(value), 'stack-assign': () => assignStack(), 'stack-reset': () => assignStack(true),
        'stack-select': () => { document.querySelectorAll('.stack-choice:not([hidden]) input').forEach(input => { input.checked = true; }); updateStackSelection(); },
        'stack-clear': () => { document.querySelectorAll('#stackChoices input').forEach(input => { input.checked = false; }); updateStackSelection(); },
        diagnostics: showDiagnostics, 'copy-diagnostics': () => copyText(document.getElementById('diagnosticsText')?.textContent, button), 'log-download': downloadLogs,
        'log-pause': () => {
            if (!logState) return;
            logState.paused = !logState.paused;
            button.textContent = logState.paused ? 'Resume' : 'Pause';
            if (logState.paused) clearTimeout(logTimer); else refreshLogs();
        },
    };
    actions[button.dataset.action]?.();
});
document.getElementById('searchInput').value = typeof preferences.search === 'string' ? preferences.search : '';
if (['cpu','mem','containers','name'].includes(preferences.sort)) document.getElementById('sortBy').value = preferences.sort;
document.getElementById('searchInput').addEventListener('input', () => renderDashboard(true));
document.getElementById('sortBy').addEventListener('change', () => renderDashboard(true));

const pausedPill = document.getElementById('orderPausedPill');
if (pausedPill) {
    pausedPill.addEventListener('click', () => {
        renderDashboard(true);
    });
}

const stacksCont = document.getElementById('stacksContainer');
if (stacksCont) {
    stacksCont.addEventListener('pointerenter', () => { isPointerOverList = true; });
    stacksCont.addEventListener('pointerleave', () => { isPointerOverList = false; checkAutoResort(); });
    stacksCont.addEventListener('pointerover', (e) => {
        if (e.target.closest('.stack-row, .container-row')) isPointerOverList = true;
    });
    stacksCont.addEventListener('pointerout', (e) => {
        if (!e.relatedTarget || !stacksCont.contains(e.relatedTarget)) {
            isPointerOverList = false;
            checkAutoResort();
        }
    });
}
setQuickFilter(activeQuickFilter);
fetchStats();
startInterval();

document.addEventListener('keydown', event => { if ((event.key === 'Enter' || event.key === ' ') && event.target.matches('[role=button][data-action]')) { event.preventDefault(); event.target.click(); } });

document.addEventListener('keydown', event => {
    const overlay = document.getElementById('modalOverlay');
    if (event.key !== 'Tab' || overlay.classList.contains('hidden')) return;
    const focusable = [...overlay.querySelectorAll('button, input, select, a[href], [tabindex="0"]')].filter(el => !el.disabled && el.getClientRects().length);
    const first = focusable[0], last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
    if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
});

document.addEventListener('click', event => { const filters = document.querySelector('.filters'); if (!filters.contains(event.target) || event.target.closest('.qf-btn')) filters.open = false; });

historyChart.start();
document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
        clearInterval(refreshInterval);
        statsAbort?.abort();
        historyChart.stop();
        clearTimeout(logTimer);
        logAbort?.abort();
        stopAllInlineLogs();
    } else {
        if (autoRefresh) { fetchStats(); startInterval(); historyChart.start(); }
        if (logState && !logState.paused) refreshLogs();
    }
});
