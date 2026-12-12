/* Unified history chart component: host, per-container and per-stack usage graphs.
 * Supports 5m/15m/1h in-memory live streaming and 24h/7d/30d SQLite rollup series,
 * optional GPU/VRAM overlay, smooth animated insertion, and pauses when hidden.
 */

function formatBytes(bytes) {
    if (!bytes || bytes <= 0 || !Number.isFinite(bytes)) return '0 B';
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    const i = Math.floor(Math.log(bytes) / Math.log(1024));
    return `${(bytes / Math.pow(1024, i)).toFixed(i > 1 ? 1 : 0)} ${units[i] || 'B'}`;
}

const STACK_PALETTE = [
    { stroke: '#6382ff', fill: 'rgba(99, 130, 255, 0.38)', dimFill: 'rgba(99, 130, 255, 0.08)' },
    { stroke: '#34d399', fill: 'rgba(52, 211, 153, 0.38)', dimFill: 'rgba(52, 211, 153, 0.08)' },
    { stroke: '#38bdf8', fill: 'rgba(56, 189, 248, 0.38)', dimFill: 'rgba(56, 189, 248, 0.08)' },
    { stroke: '#f59e0b', fill: 'rgba(245, 158, 11, 0.38)', dimFill: 'rgba(245, 158, 11, 0.08)' },
    { stroke: '#a78bfa', fill: 'rgba(167, 139, 250, 0.38)', dimFill: 'rgba(167, 139, 250, 0.08)' },
    { stroke: '#f43f5e', fill: 'rgba(244, 63, 94, 0.38)', dimFill: 'rgba(244, 63, 94, 0.08)' },
    { stroke: '#2dd4bf', fill: 'rgba(45, 212, 191, 0.38)', dimFill: 'rgba(45, 212, 191, 0.08)' },
    { stroke: '#fb923c', fill: 'rgba(251, 146, 60, 0.38)', dimFill: 'rgba(251, 146, 60, 0.08)' }
];

class HistoryChart {
    constructor(canvas, tooltip, status, options = {}) {
        this.canvas = canvas;
        this.tooltip = tooltip;
        this.status = status;
        this.options = {
            type: 'host', // 'host' | 'container' | 'stack'
            name: '',
            panel: null,
            ...options
        };
        this.points = [];
        this.cursor = 0;
        this.capacity = {};
        this.containers = options.containers ? [...options.containers] : [];
        this.range = options.range || 300;
        this.pending = false;
        this.frame = 0;
        this.timer = null;
        this.abort = null;
        this.hover = null;
        this.highlighted = null;

        this.currentTime = null;
        this.prevTime = null;
        this.targetTime = null;
        this.prevPoint = null;
        this.targetPoint = null;
        this.cpuCeiling = 10;

        tooltip.innerHTML = '<time class="history-time"></time><div class="history-tooltip-row"><span class="history-cpu-label">CPU</span><strong class="history-cpu-value"></strong><span class="history-cpu-percent"></span></div><div class="history-tooltip-row"><span class="history-ram-label">RAM</span><strong class="history-ram-value"></strong><span class="history-ram-percent"></span></div><div class="history-tooltip-row history-gpu-row" hidden><span class="history-gpu-label">GPU</span><strong class="history-gpu-value"></strong><span class="history-gpu-percent"></span></div><div class="history-breakdown"></div>';
        this.tooltipFields = Object.fromEntries(['time', 'cpu-value', 'cpu-percent', 'ram-value', 'ram-percent', 'gpu-value', 'gpu-percent'].map(key => [key, tooltip.querySelector(`.history-${key}`)]));
        this.gpuRowEl = tooltip.querySelector('.history-gpu-row');
        this.breakdownEl = tooltip.querySelector('.history-breakdown');

        canvas.addEventListener('pointermove', event => {
            const bounds = canvas.getBoundingClientRect();
            this.hover = Math.max(8, Math.min(bounds.width - 8, event.clientX - bounds.left));
            this.draw();
        });
        canvas.addEventListener('pointerleave', () => {
            this.hover = null;
            tooltip.hidden = true;
            this.draw();
        });

        this.resize = new ResizeObserver(() => {
            if (!document.hidden && this.canvas.clientWidth > 0) this.draw();
        });
        this.resize.observe(canvas);

        this.onVisibilityChange = () => {
            if (document.hidden) {
                cancelAnimationFrame(this.frame);
            } else if (this.timer) {
                this.fetch();
            }
        };
        document.addEventListener('visibilitychange', this.onVisibilityChange);

        if (this.options.panel) {
            this.options.panel.querySelectorAll('[data-range]').forEach(btn => {
                btn.addEventListener('click', (e) => {
                    e.stopPropagation();
                    this.setRange(Number(btn.dataset.range));
                });
            });
        }
    }

    setHighlight(containerName) {
        if (this.highlighted === containerName) return;
        this.highlighted = containerName;
        this.draw();
    }

    setRange(seconds) {
        const wasLong = this.range > 3600;
        const isLong = seconds > 3600;
        this.range = seconds;
        this.cursor = 0;
        if (wasLong !== isLong || isLong) {
            this.points = [];
        }
        this.prevTime = null;
        this.targetTime = null;
        this.prevPoint = null;
        this.targetPoint = null;
        this.currentTime = this.points.length ? this.points[this.points.length - 1].timestamp : null;
        const selector = this.options.panel ? this.options.panel.querySelectorAll('[data-range]') : document.querySelectorAll('.history-panel:not(.container-history-panel):not(.stack-history-panel) [data-range]');
        selector.forEach(el => el.setAttribute('aria-pressed', Number(el.dataset.range) === seconds));
        this.updateStatus();
        this.draw(1);
        this.fetch();
    }

    updateStatus() {
        const rangeLabels = { 300: '5 minutes', 900: '15 minutes', 3600: '1 hour', 86400: '24 hours', 604800: '7 days', 2592000: '30 days' };
        const label = rangeLabels[this.range] || (this.range >= 86400 ? `${Math.round(this.range / 86400)}d` : `${Math.round(this.range / 60)}m`);
        if (!this.status) return;
        if (!this.points.length) {
            this.status.textContent = this.range > 3600 ? `No SQLite history yet for ${label}` : `Collecting samples… (range: ${label})`;
            return;
        }
        const earliest = this.points[0].timestamp;
        const latest = (this.currentTime != null) ? this.currentTime : this.points[this.points.length - 1].timestamp;
        const dataSpan = Math.max(0, latest - earliest);
        if (dataSpan < this.range * 0.92) {
            let spanText;
            if (dataSpan >= 86400) {
                const days = Math.floor(dataSpan / 86400);
                const hrs = Math.floor((dataSpan % 86400) / 3600);
                spanText = hrs > 0 ? `${days}d ${hrs}h` : `${days}d`;
            } else if (dataSpan >= 3600) {
                const hrs = Math.floor(dataSpan / 3600);
                const mins = Math.floor((dataSpan % 3600) / 60);
                spanText = mins > 0 ? `${hrs}h ${mins}m` : `${hrs}h`;
            } else {
                const mins = Math.floor(dataSpan / 60);
                const secs = Math.round(dataSpan % 60);
                spanText = mins > 0 ? `${mins}m ${secs}s` : `${secs}s`;
            }
            this.status.textContent = `Last ${spanText} · range ${label}`;
        } else {
            this.status.textContent = `Showing last ${label}`;
        }
    }

    start() {
        this.stop();
        this.fetch();
        const cadence = this.range > 3600 ? 15000 : this.options.type === 'host' ? 1000 : 2000;
        this.timer = setInterval(() => this.fetch(), cadence);
    }

    stop() {
        if (this.timer) clearInterval(this.timer);
        this.timer = null;
        cancelAnimationFrame(this.frame);
        this.frame = 0;
        this.abort?.abort();
        this.tooltip.hidden = true;
        this.hover = null;
        this.highlighted = null;
        this.prevPoint = null;
        this.targetPoint = null;
    }

    destroy() {
        this.stop();
        this.resize.disconnect();
        document.removeEventListener('visibilitychange', this.onVisibilityChange);
    }

    compact() {
        const now = Date.now() / 1000;
        const keepWindow = Math.max(3600, this.range);
        if (this.options.type === 'host' && this.range <= 3600) {
            const cutoff = now - 300;
            const buckets = new Map();
            const recent = [];
            for (const point of this.points) {
                if (point.timestamp < now - 3600) continue;
                if (point.timestamp > cutoff) { recent.push(point); continue; }
                const timestamp = Math.floor(point.timestamp / 10) * 10;
                if (!buckets.has(timestamp)) buckets.set(timestamp, { timestamp, sums: [0, 0, 0, 0], counts: [0, 0, 0, 0] });
                const bucket = buckets.get(timestamp);
                ['host_cpu', 'host_memory', 'host_gpu', 'host_vram'].forEach((key, i) => {
                    if (Number.isFinite(point[key])) {
                        const weight = (i < 2 ? point.counts?.[i] : null) ?? 1;
                        bucket.sums[i] += point[key] * weight;
                        bucket.counts[i] += weight;
                    }
                });
            }
            const coarse = [...buckets.values()].slice(-330).map(b => ({
                timestamp: b.timestamp,
                counts: b.counts.slice(0, 2),
                host_cpu: b.counts[0] ? b.sums[0] / b.counts[0] : null,
                host_memory: b.counts[1] ? b.sums[1] / b.counts[1] : null,
                host_gpu: b.counts[2] ? b.sums[2] / b.counts[2] : null,
                host_vram: b.counts[3] ? b.sums[3] / b.counts[3] : null
            }));
            this.points = coarse.concat(recent.slice(-300));
        } else {
            const seen = new Set();
            const filtered = [];
            for (let i = this.points.length - 1; i >= 0; i--) {
                const p = this.points[i];
                if (p.timestamp < now - keepWindow) break;
                if (!seen.has(p.timestamp)) {
                    seen.add(p.timestamp);
                    filtered.unshift(p);
                }
            }
            this.points = filtered;
        }
    }

    async fetch() {
        if (this.pending || document.hidden) return;
        this.pending = true;
        const abort = this.abort = new AbortController();
        try {
            let url;
            if (this.options.type === 'container') {
                url = `/api/history/container?name=${encodeURIComponent(this.options.name)}&range=${this.range}&since=${this.cursor}`;
            } else if (this.options.type === 'stack') {
                const queryName = this.options.rawName || this.options.name;
                const containersParam = this.options.containers && this.options.containers.length ? `&containers=${encodeURIComponent(this.options.containers.join(','))}` : '';
                url = `/api/history/stack?name=${encodeURIComponent(queryName)}&range=${this.range}&since=${this.cursor}${containersParam}`;
            } else {
                const rangeQs = this.range > 3600 ? `&range=${this.range}` : '';
                url = `/api/history?since=${this.cursor}${rangeQs}`;
            }
            let response = await fetch(url, { signal: abort.signal });
            if (!response.ok && this.options.type === 'stack') {
                const queryName = this.options.rawName || this.options.name;
                const fallbackName = queryName !== this.options.name ? this.options.name : this.options.name.toLowerCase();
                if (fallbackName && fallbackName !== queryName) {
                    const containersParam = this.options.containers && this.options.containers.length ? `&containers=${encodeURIComponent(this.options.containers.join(','))}` : '';
                    const fallbackUrl = `/api/history/stack?name=${encodeURIComponent(fallbackName)}&range=${this.range}&since=${this.cursor}${containersParam}`;
                    const fallbackRes = await fetch(fallbackUrl, { signal: abort.signal });
                    if (fallbackRes.ok) {
                        response = fallbackRes;
                        this.options.rawName = fallbackName;
                    }
                }
            }
            if (!response.ok) throw new Error('History unavailable');
            const data = await response.json();
            if (document.hidden || abort.signal.aborted) return;
            if (data.reset) this.points = [];
            if (data.capacity) this.capacity = data.capacity;
            if (data.containers) this.containers = data.containers;

            const arrived = data.points && data.points.length > 0;
            if (arrived) {
                const lastExisting = this.points.length ? this.points[this.points.length - 1] : null;
                this.points.push(...data.points);
                this.cursor = data.cursor;
                this.compact();
                this.updateStatus();

                const newLast = this.points[this.points.length - 1];
                if (this.range <= 3600 && lastExisting && newLast && newLast.timestamp > lastExisting.timestamp) {
                    this.prevTime = this.currentTime || lastExisting.timestamp;
                    this.targetTime = newLast.timestamp;
                    this.prevPoint = lastExisting;
                    this.targetPoint = newLast;
                    this.animate();
                } else {
                    this.currentTime = newLast ? newLast.timestamp : Date.now() / 1000;
                    this.prevTime = null;
                    this.targetTime = null;
                    this.prevPoint = null;
                    this.targetPoint = null;
                    this.draw(1);
                }
            } else {
                this.updateStatus();
                this.draw(1);
            }
        } catch (error) {
            if (error.name !== 'AbortError' && this.status) this.status.textContent = 'History unavailable';
        } finally {
            this.pending = false;
        }
    }

    animate() {
        cancelAnimationFrame(this.frame);
        if (matchMedia('(prefers-reduced-motion: reduce)').matches) {
            this.currentTime = this.targetTime;
            this.prevPoint = null;
            this.targetPoint = null;
            this.draw(1);
            return;
        }
        const start = performance.now();
        const duration = 300;
        const tick = time => {
            if (document.hidden) return;
            const progress = Math.min(1, (time - start) / duration);
            const ease = 1 - Math.pow(1 - progress, 3);
            if (this.prevTime != null && this.targetTime != null) {
                this.currentTime = this.prevTime + (this.targetTime - this.prevTime) * ease;
            }
            this.draw(ease);
            if (progress < 1) {
                this.frame = requestAnimationFrame(tick);
            } else {
                this.frame = 0;
                this.currentTime = this.targetTime;
                this.prevPoint = null;
                this.targetPoint = null;
                this.draw(1);
            }
        };
        this.frame = requestAnimationFrame(tick);
    }

    curve(context, points) {
        if (!points.length) return;
        context.moveTo(points[0].x, points[0].y);
        if (points.length < 2) return;
        const slopes = points.slice(1).map((p, i) => (p.y - points[i].y) / Math.max(0.001, p.x - points[i].x));
        const tangents = points.map((_, i) => i === 0 ? slopes[0] : i === points.length - 1 ? slopes[i - 1] : slopes[i - 1] * slopes[i] <= 0 ? 0 : 2 / (1 / slopes[i - 1] + 1 / slopes[i]));
        slopes.forEach((slope, i) => {
            if (!slope) { tangents[i] = tangents[i + 1] = 0; return; }
            const a = tangents[i] / slope, b = tangents[i + 1] / slope;
            const length = Math.hypot(a, b);
            if (length > 3) { tangents[i] = 3 * a / length * slope; tangents[i + 1] = 3 * b / length * slope; }
        });
        for (let i = 0; i < points.length - 1; i++) {
            const a = points[i], b = points[i + 1], dx = (b.x - a.x) / 3;
            context.bezierCurveTo(a.x + dx, a.y + dx * tangents[i], b.x - dx, b.y - dx * tangents[i + 1], b.x, b.y);
        }
    }

    showTooltip(point) {
        const percent = value => Number.isFinite(value) ? `${value.toFixed(1)}%` : 'Unavailable';
        const threads = this.capacity.cpu_threads || 1;
        const memory = this.capacity.memory_bytes || 0;

        const dt = new Date(point.timestamp * 1000);
        this.tooltipFields.time.textContent = this.range > 3600
            ? dt.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
            : dt.toLocaleTimeString();
        if (this.breakdownEl) this.breakdownEl.innerHTML = '';
        if (this.gpuRowEl) this.gpuRowEl.hidden = true;

        if (this.options.type === 'host') {
            const cpu = Number.isFinite(point.host_cpu) && threads > 0 ? `${(point.host_cpu / 100 * threads).toFixed(2)} / ${threads} CPUs` : 'Unavailable';
            let ram = 'Unavailable';
            if (Number.isFinite(point.host_memory) && memory > 0) {
                const unit = memory >= 1024 ** 3 ? 1024 ** 3 : 1024 ** 2;
                const label = unit === 1024 ** 3 ? 'GiB' : 'MiB';
                ram = `${(point.host_memory / 100 * memory / unit).toFixed(1)} / ${(memory / unit).toFixed(1)} ${label}`;
            }
            this.tooltipFields['cpu-value'].textContent = cpu;
            this.tooltipFields['cpu-value'].title = 'Equivalent logical CPUs in use; 100% uses all logical CPUs.';
            this.tooltipFields['cpu-percent'].textContent = percent(point.host_cpu);
            this.tooltipFields['ram-value'].textContent = ram;
            this.tooltipFields['ram-percent'].textContent = percent(point.host_memory);

            if (this.gpuRowEl && (Number.isFinite(point.host_gpu) || Number.isFinite(point.host_vram))) {
                this.gpuRowEl.hidden = false;
                this.tooltipFields['gpu-value'].textContent = Number.isFinite(point.host_vram) ? `VRAM ${formatBytes(point.host_vram)}` : 'Active';
                this.tooltipFields['gpu-percent'].textContent = Number.isFinite(point.host_gpu) ? `${point.host_gpu.toFixed(1)}%` : '—';
            }
        } else if (this.options.type === 'container') {
            const cpuVal = point.cpu ?? point.host_cpu;
            const cpu = Number.isFinite(cpuVal) && threads > 0 ? `${(cpuVal / 100).toFixed(2)} / ${threads} CPUs` : 'Unavailable';
            const memUsed = point.memory;
            const memLimit = this.capacity.mem_limit_bytes || memory;
            const ram = Number.isFinite(memUsed) ? `${formatBytes(memUsed)} / ${formatBytes(memLimit)}` : 'Unavailable';
            const ramPct = Number.isFinite(memUsed) && memory > 0 ? (memUsed / memory * 100) : null;

            this.tooltipFields['cpu-value'].textContent = cpu;
            this.tooltipFields['cpu-value'].title = 'Container CPU usage across logical CPUs.';
            this.tooltipFields['cpu-percent'].textContent = percent(cpuVal);
            this.tooltipFields['ram-value'].textContent = ram;
            this.tooltipFields['ram-percent'].textContent = percent(ramPct);

            if (this.gpuRowEl && (Number.isFinite(point.gpu) || Number.isFinite(point.vram))) {
                this.gpuRowEl.hidden = false;
                this.tooltipFields['gpu-value'].textContent = Number.isFinite(point.vram) ? `VRAM ${formatBytes(point.vram)}` : 'Active';
                this.tooltipFields['gpu-percent'].textContent = Number.isFinite(point.gpu) ? `${point.gpu.toFixed(1)}%` : '—';
            }
        } else if (this.options.type === 'stack') {
            const totalCpu = point.total_cpu ?? 0;
            const totalMem = point.total_memory ?? 0;
            const cpu = `${totalCpu.toFixed(1)}%`;
            const ram = formatBytes(totalMem);
            const ramPct = memory > 0 ? (totalMem / memory * 100) : null;

            this.tooltipFields['cpu-value'].textContent = cpu;
            this.tooltipFields['cpu-percent'].textContent = threads > 0 ? `${(totalCpu / threads).toFixed(1)}% host` : '';
            this.tooltipFields['ram-value'].textContent = ram;
            this.tooltipFields['ram-percent'].textContent = percent(ramPct);

            if (this.gpuRowEl && (Number.isFinite(point.total_gpu) || Number.isFinite(point.total_vram))) {
                this.gpuRowEl.hidden = false;
                this.tooltipFields['gpu-value'].textContent = Number.isFinite(point.total_vram) ? `VRAM ${formatBytes(point.total_vram)}` : 'Active';
                this.tooltipFields['gpu-percent'].textContent = Number.isFinite(point.total_gpu) ? `${point.total_gpu.toFixed(1)}%` : '—';
            }

            if (point.by_container && this.breakdownEl) {
                const cNames = Object.keys(point.by_container).sort((a, b) => (point.by_container[b].cpu || 0) - (point.by_container[a].cpu || 0));
                this.breakdownEl.innerHTML = `
                    <div style="border-top:1px solid rgba(255,255,255,0.08);margin-top:6px;padding-top:4px;">
                        ${cNames.map(cName => {
                            const c = point.by_container[cName];
                            return `<div class="history-tooltip-row" style="font-size:11px;grid-template-columns:minmax(0,1fr) auto auto;gap:8px;">
                                <span class="truncate" style="color:var(--text);">${cName}</span>
                                <strong style="color:var(--cpu);">${(c.cpu || 0).toFixed(1)}%</strong>
                                <span style="color:var(--muted);">${formatBytes(c.memory)}</span>
                            </div>`;
                        }).join('')}
                    </div>
                `;
            }
        }
    }

    draw(progress = 1) {
        if (document.hidden || !this.canvas) return;
        const canvas = this.canvas, width = canvas.clientWidth, height = canvas.clientHeight;
        if (!width || !height) return;
        const ratio = devicePixelRatio || 1;
        if (canvas.width !== Math.round(width * ratio) || canvas.height !== Math.round(height * ratio)) {
            canvas.width = Math.round(width * ratio);
            canvas.height = Math.round(height * ratio);
        }
        const context = canvas.getContext('2d');
        context.setTransform(ratio, 0, 0, ratio, 0, 0);
        context.clearRect(0, 0, width, height);

        const left = 8, right = width - 8;
        const now = Date.now() / 1000;
        let start, end, windowDuration;

        if (!this.points.length) {
            windowDuration = Math.max(60, this.range);
            start = now - windowDuration;
            end = now;
        } else {
            const earliest = this.points[0].timestamp;
            const latest = (this.currentTime != null) ? this.currentTime : this.points[this.points.length - 1].timestamp;
            const dataSpan = Math.max(0, latest - earliest);
            if (dataSpan >= this.range) {
                start = latest - this.range;
                end = latest;
                windowDuration = this.range;
            } else {
                windowDuration = Math.min(this.range, Math.max(this.range > 3600 ? 300 : 60, dataSpan));
                start = earliest;
                end = earliest + windowDuration;
            }
        }

        let visible;
        if (this.prevPoint && this.targetPoint && progress < 1) {
            const boundaryTime = this.targetPoint.timestamp;
            visible = this.points.filter(p => p.timestamp >= start && p.timestamp < boundaryTime);
            const tCurr = (this.currentTime != null) ? this.currentTime : (this.prevPoint.timestamp + (boundaryTime - this.prevPoint.timestamp) * progress);

            if (this.options.type === 'stack') {
                const prevBy = this.prevPoint.by_container || {};
                const targetBy = this.targetPoint.by_container || {};
                const allKeys = [...new Set([...Object.keys(prevBy), ...Object.keys(targetBy)])];
                const byContainer = {};
                for (const k of allKeys) {
                    const pC = prevBy[k] || { cpu: 0, memory: 0 };
                    const tC = targetBy[k] || { cpu: 0, memory: 0 };
                    byContainer[k] = {
                        cpu: (pC.cpu || 0) + ((tC.cpu || 0) - (pC.cpu || 0)) * progress,
                        memory: (pC.memory || 0) + ((tC.memory || 0) - (pC.memory || 0)) * progress
                    };
                }
                const prevCpu = this.prevPoint.total_cpu ?? 0;
                const targetCpu = this.targetPoint.total_cpu ?? 0;
                const prevMem = this.prevPoint.total_memory ?? 0;
                const targetMem = this.targetPoint.total_memory ?? 0;
                visible.push({
                    timestamp: tCurr,
                    total_cpu: prevCpu + (targetCpu - prevCpu) * progress,
                    total_memory: prevMem + (targetMem - prevMem) * progress,
                    total_gpu: this.targetPoint.total_gpu ?? null,
                    total_vram: this.targetPoint.total_vram ?? null,
                    by_container: byContainer
                });
            } else if (this.options.type === 'host') {
                const prevCpu = this.prevPoint.host_cpu;
                const targetCpu = this.targetPoint.host_cpu;
                const prevMem = this.prevPoint.host_memory;
                const targetMem = this.targetPoint.host_memory;
                const prevGpu = this.prevPoint.host_gpu;
                const targetGpu = this.targetPoint.host_gpu;
                visible.push({
                    timestamp: tCurr,
                    host_cpu: Number.isFinite(prevCpu) && Number.isFinite(targetCpu) ? prevCpu + (targetCpu - prevCpu) * progress : (targetCpu ?? prevCpu),
                    host_memory: Number.isFinite(prevMem) && Number.isFinite(targetMem) ? prevMem + (targetMem - prevMem) * progress : (targetMem ?? prevMem),
                    host_gpu: Number.isFinite(prevGpu) && Number.isFinite(targetGpu) ? prevGpu + (targetGpu - prevGpu) * progress : (targetGpu ?? prevGpu),
                    host_vram: this.targetPoint.host_vram ?? this.prevPoint.host_vram ?? null
                });
            } else {
                const prevCpu = this.prevPoint.cpu;
                const targetCpu = this.targetPoint.cpu;
                const prevMem = this.prevPoint.memory;
                const targetMem = this.targetPoint.memory;
                visible.push({
                    timestamp: tCurr,
                    cpu: Number.isFinite(prevCpu) && Number.isFinite(targetCpu) ? prevCpu + (targetCpu - prevCpu) * progress : (targetCpu ?? prevCpu),
                    memory: Number.isFinite(prevMem) && Number.isFinite(targetMem) ? prevMem + (targetMem - prevMem) * progress : (targetMem ?? prevMem),
                    gpu: this.targetPoint.gpu ?? this.prevPoint.gpu ?? null,
                    vram: this.targetPoint.vram ?? this.prevPoint.vram ?? null
                });
            }
        } else {
            visible = this.points.filter(p => p.timestamp >= start && p.timestamp <= end);
        }

        const cpuTop = 10;
        const cpuHeight = Math.max(54, Math.round((height - 34) * 0.68));
        const cpuBottom = cpuTop + cpuHeight;
        const ramTop = cpuBottom + 10;
        const ramBottom = height - 10;
        const hostMemTotal = this.capacity.memory_bytes || 1;
        const gapLimit = this.range > 3600 ? Math.max(600, this.range / 48) : null;

        if (this.options.type === 'stack') {
            const allContainers = this.containers.length ? [...this.containers] : [...new Set(visible.flatMap(p => Object.keys(p.by_container || {})))].sort();
            let maxCpu = 0;
            for (const p of visible) {
                const total = p.total_cpu ?? 0;
                if (total > maxCpu) maxCpu = total;
            }
            let rawCeiling = 10;
            if (maxCpu > 100) rawCeiling = Math.ceil(maxCpu / 50) * 50;
            else if (maxCpu > 50) rawCeiling = 100;
            else if (maxCpu > 25) rawCeiling = 50;
            else if (maxCpu > 10) rawCeiling = 25;
            if (!this.cpuCeiling || rawCeiling > this.cpuCeiling) this.cpuCeiling = rawCeiling;
            else if (rawCeiling < this.cpuCeiling && maxCpu < this.cpuCeiling * 0.75) this.cpuCeiling = rawCeiling;
            const cpuCeiling = this.cpuCeiling;

            context.strokeStyle = 'rgba(255,255,255,.06)';
            context.lineWidth = 1;
            const cpuSteps = cpuCeiling <= 25 ? [10] : cpuCeiling <= 50 ? [25] : [cpuCeiling * 0.25, cpuCeiling * 0.5, cpuCeiling * 0.75];
            for (const step of cpuSteps) {
                const y = cpuBottom - (step / cpuCeiling) * (cpuBottom - cpuTop);
                context.beginPath(); context.moveTo(left, y); context.lineTo(right, y); context.stroke();
            }
            context.beginPath(); context.moveTo(left, cpuTop); context.lineTo(right, cpuTop); context.stroke();
            context.beginPath(); context.moveTo(left, cpuBottom); context.lineTo(right, cpuBottom); context.stroke();

            context.fillStyle = 'rgba(255,255,255,.52)';
            context.font = '10px ui-monospace, SFMono-Regular, monospace';
            context.fillText(`${cpuCeiling}%`, left + 4, cpuTop + 11);
            context.fillText('CPU (stacked)', left + 4, cpuBottom - 5);

            context.beginPath(); context.moveTo(left, ramTop); context.lineTo(right, ramTop); context.stroke();
            context.beginPath(); context.moveTo(left, ramBottom); context.lineTo(right, ramBottom); context.stroke();
            const latestPt = visible[visible.length - 1];
            const currentTotalRamPct = latestPt ? (latestPt.total_memory / hostMemTotal * 100) : null;
            context.fillText(currentTotalRamPct != null ? `RAM ${currentTotalRamPct.toFixed(1)}%` : 'RAM (stacked)', left + 4, ramTop + 11);

            if (visible.length && allContainers.length) {
                const xs = visible.map(p => left + ((p.timestamp - start) / windowDuration) * (right - left));
                let cpuBase = visible.map(() => 0);
                let ramBase = visible.map(() => 0);

                allContainers.forEach((cName, cIdx) => {
                    const color = STACK_PALETTE[cIdx % STACK_PALETTE.length];
                    const isHighlighted = this.highlighted === cName;
                    const isAnyHighlighted = Boolean(this.highlighted);
                    const cpuTops = [];
                    const ramTops = [];

                    visible.forEach((p, i) => {
                        const cData = p.by_container?.[cName] || { cpu: 0, memory: 0 };
                        const cCpu = cData.cpu || 0;
                        const cRamPct = ((cData.memory || 0) / hostMemTotal) * 100;

                        const cpuY0 = cpuBottom - (Math.max(0, Math.min(cpuCeiling, cpuBase[i])) / cpuCeiling) * (cpuBottom - cpuTop);
                        const nextCpu = cpuBase[i] + cCpu;
                        const cpuY1 = cpuBottom - (Math.max(0, Math.min(cpuCeiling, nextCpu)) / cpuCeiling) * (cpuBottom - cpuTop);
                        cpuBase[i] = nextCpu;
                        cpuTops.push({ x: xs[i], y0: cpuY0, y1: cpuY1 });

                        const ramY0 = ramBottom - (Math.max(0, Math.min(100, ramBase[i])) / 100) * (ramBottom - ramTop);
                        const nextRam = ramBase[i] + cRamPct;
                        const ramY1 = ramBottom - (Math.max(0, Math.min(100, nextRam)) / 100) * (ramBottom - ramTop);
                        ramBase[i] = nextRam;
                        ramTops.push({ x: xs[i], y0: ramY0, y1: ramY1 });
                    });

                    context.beginPath();
                    context.moveTo(cpuTops[0].x, cpuTops[0].y1);
                    for (let i = 1; i < cpuTops.length; i++) context.lineTo(cpuTops[i].x, cpuTops[i].y1);
                    for (let i = cpuTops.length - 1; i >= 0; i--) context.lineTo(cpuTops[i].x, cpuTops[i].y0);
                    context.closePath();
                    context.fillStyle = isHighlighted ? color.fill.replace('0.38', '0.72') : isAnyHighlighted ? color.dimFill : color.fill;
                    context.fill();
                    context.strokeStyle = isHighlighted ? color.stroke : isAnyHighlighted ? 'transparent' : color.stroke;
                    context.lineWidth = isHighlighted ? 2 : 1;
                    context.stroke();

                    context.beginPath();
                    context.moveTo(ramTops[0].x, ramTops[0].y1);
                    for (let i = 1; i < ramTops.length; i++) context.lineTo(ramTops[i].x, ramTops[i].y1);
                    for (let i = ramTops.length - 1; i >= 0; i--) context.lineTo(ramTops[i].x, ramTops[i].y0);
                    context.closePath();
                    context.fillStyle = isHighlighted ? color.fill.replace('0.38', '0.72') : isAnyHighlighted ? color.dimFill : color.fill;
                    context.fill();
                    context.strokeStyle = isHighlighted ? color.stroke : isAnyHighlighted ? 'transparent' : color.stroke;
                    context.lineWidth = isHighlighted ? 2 : 1;
                    context.stroke();
                });
            }
        } else {
            const isHost = this.options.type === 'host';
            const getCpuVal = p => isHost ? p.host_cpu : p.cpu;
            const getRamPct = p => isHost ? p.host_memory : (Number.isFinite(p.memory) ? (p.memory / hostMemTotal * 100) : null);
            const getGpuVal = p => isHost ? p.host_gpu : p.gpu;
            const hasGpuSeries = visible.some(p => Number.isFinite(getGpuVal(p)));

            if (isHost) {
                const legendEl = document.getElementById('hostGpuLegend');
                if (legendEl) legendEl.hidden = !hasGpuSeries;
                const metaEl = document.getElementById('historyMeta');
                if (metaEl) metaEl.textContent = hasGpuSeries ? 'Host CPU / RAM / GPU' : 'Host CPU / RAM';
            }

            const smoothedCpu = visible.map((p, i) => {
                const val = getCpuVal(p);
                if (!Number.isFinite(val)) return null;
                if (this.range > 3600) return val;
                let sum = val, count = 1;
                if (i > 0) {
                    const prev = getCpuVal(visible[i - 1]);
                    if (Number.isFinite(prev) && Math.abs(p.timestamp - visible[i - 1].timestamp) <= 3) { sum += prev; count++; }
                }
                if (i < visible.length - 1) {
                    const next = getCpuVal(visible[i + 1]);
                    if (Number.isFinite(next) && Math.abs(visible[i + 1].timestamp - p.timestamp) <= 3) { sum += next; count++; }
                }
                return sum / count;
            });

            let maxCpu = 0;
            for (const val of smoothedCpu) {
                if (val != null && val > maxCpu) maxCpu = val;
            }
            if (hasGpuSeries) {
                for (const p of visible) {
                    const g = getGpuVal(p);
                    if (Number.isFinite(g) && g > maxCpu) maxCpu = g;
                }
            }
            let rawCeiling = 10;
            if (maxCpu > 100) rawCeiling = Math.ceil(maxCpu / 50) * 50;
            else if (maxCpu > 50) rawCeiling = 100;
            else if (maxCpu > 25) rawCeiling = 50;
            else if (maxCpu > 10) rawCeiling = 25;

            if (!this.cpuCeiling || rawCeiling > this.cpuCeiling) this.cpuCeiling = rawCeiling;
            else if (rawCeiling < this.cpuCeiling && maxCpu < this.cpuCeiling * 0.75) this.cpuCeiling = rawCeiling;
            const cpuCeiling = this.cpuCeiling;

            context.strokeStyle = 'rgba(255,255,255,.06)';
            context.lineWidth = 1;
            const cpuSteps = cpuCeiling === 100 ? [25, 50, 75] : cpuCeiling === 50 ? [25] : cpuCeiling === 25 ? [10] : [5];
            for (const step of cpuSteps) {
                const y = cpuBottom - (step / cpuCeiling) * (cpuBottom - cpuTop);
                context.beginPath(); context.moveTo(left, y); context.lineTo(right, y); context.stroke();
            }
            context.beginPath(); context.moveTo(left, cpuTop); context.lineTo(right, cpuTop); context.stroke();
            context.beginPath(); context.moveTo(left, cpuBottom); context.lineTo(right, cpuBottom); context.stroke();

            context.fillStyle = 'rgba(255,255,255,.52)';
            context.font = '10px ui-monospace, SFMono-Regular, monospace';
            context.fillText(`${cpuCeiling}%`, left + 4, cpuTop + 11);
            context.fillText(hasGpuSeries ? 'CPU / GPU' : 'CPU', left + 4, cpuBottom - 5);

            // Render CPU Curve (#6382ff)
            let cpuSegment = [];
            const flushCpu = () => {
                if (!cpuSegment.length) return;
                context.beginPath();
                this.curve(context, cpuSegment);
                context.strokeStyle = '#6382ff';
                context.lineWidth = 1.8;
                context.lineJoin = 'round';
                context.lineCap = 'round';
                context.stroke();

                if (cpuSegment.length > 1) {
                    context.lineTo(cpuSegment[cpuSegment.length - 1].x, cpuBottom);
                    context.lineTo(cpuSegment[0].x, cpuBottom);
                    context.closePath();
                    const grad = context.createLinearGradient(0, cpuTop, 0, cpuBottom);
                    grad.addColorStop(0, 'rgba(99,130,255,.22)');
                    grad.addColorStop(1, 'rgba(99,130,255,0)');
                    context.fillStyle = grad;
                    context.fill();
                }
                cpuSegment = [];
            };

            let previousCpu = null;
            visible.forEach((p, i) => {
                const val = smoothedCpu[i];
                const threshold = gapLimit ?? (p.timestamp <= end - 300 ? 25 : 3);
                const gap = previousCpu && p.timestamp - previousCpu.timestamp > threshold;
                if (gap || val == null) flushCpu();
                if (val != null) {
                    const x = left + ((p.timestamp - start) / windowDuration) * (right - left);
                    const y = cpuBottom - (Math.max(0, Math.min(cpuCeiling, val)) / cpuCeiling) * (cpuBottom - cpuTop);
                    cpuSegment.push({ x, y });
                }
                previousCpu = { timestamp: p.timestamp, val };
            });
            flushCpu();

            // Render optional GPU Curve (#a78bfa)
            if (hasGpuSeries) {
                let gpuSegment = [];
                const flushGpu = () => {
                    if (!gpuSegment.length) return;
                    context.save();
                    context.beginPath();
                    this.curve(context, gpuSegment);
                    context.strokeStyle = '#a78bfa';
                    context.lineWidth = 1.5;
                    context.lineJoin = 'round';
                    context.lineCap = 'round';
                    context.stroke();
                    context.restore();
                    gpuSegment = [];
                };
                let previousGpu = null;
                visible.forEach((p) => {
                    const val = getGpuVal(p);
                    const threshold = gapLimit ?? (p.timestamp <= end - 300 ? 25 : 5);
                    const gap = previousGpu && p.timestamp - previousGpu.timestamp > threshold;
                    if (gap || !Number.isFinite(val)) flushGpu();
                    if (Number.isFinite(val)) {
                        const x = left + ((p.timestamp - start) / windowDuration) * (right - left);
                        const y = cpuBottom - (Math.max(0, Math.min(cpuCeiling, val)) / cpuCeiling) * (cpuBottom - cpuTop);
                        gpuSegment.push({ x, y });
                    }
                    previousGpu = { timestamp: p.timestamp, val };
                });
                flushGpu();
            }

            // RAM row grid & labels
            context.strokeStyle = 'rgba(255,255,255,.06)';
            context.beginPath(); context.moveTo(left, ramTop); context.lineTo(right, ramTop); context.stroke();
            context.beginPath(); context.moveTo(left, ramBottom); context.lineTo(right, ramBottom); context.stroke();

            const latestRamPoint = [...visible].reverse().find(p => Number.isFinite(getRamPct(p)));
            const currentRam = latestRamPoint ? getRamPct(latestRamPoint) : null;
            context.fillStyle = 'rgba(255,255,255,.52)';
            context.font = '10px ui-monospace, SFMono-Regular, monospace';
            context.fillText(currentRam != null ? `RAM ${currentRam.toFixed(1)}%` : 'RAM 0–100%', left + 4, ramTop + 11);

            if (!isHost && this.capacity?.has_custom_limit && this.capacity?.mem_limit_bytes && hostMemTotal > 0) {
                const limitPct = (this.capacity.mem_limit_bytes / hostMemTotal) * 100;
                if (limitPct > 0 && limitPct <= 100) {
                    const yLimit = ramBottom - (limitPct / 100) * (ramBottom - ramTop);
                    context.save();
                    context.strokeStyle = 'rgba(244, 63, 94, 0.75)';
                    context.lineWidth = 1.5;
                    context.setLineDash([4, 4]);
                    context.beginPath();
                    context.moveTo(left, yLimit);
                    context.lineTo(right, yLimit);
                    context.stroke();
                    context.fillStyle = 'rgba(244, 63, 94, 0.9)';
                    context.fillText(`Limit ${formatBytes(this.capacity.mem_limit_bytes)}`, right - 84, yLimit - 3);
                    context.restore();
                }
            }

            // Render RAM Curve (#38bdf8)
            let ramSegment = [];
            const flushRam = () => {
                if (!ramSegment.length) return;
                context.beginPath();
                this.curve(context, ramSegment);
                context.strokeStyle = '#38bdf8';
                context.lineWidth = 1.4;
                context.lineJoin = 'round';
                context.lineCap = 'round';
                context.stroke();

                if (ramSegment.length > 1) {
                    context.lineTo(ramSegment[ramSegment.length - 1].x, ramBottom);
                    context.lineTo(ramSegment[0].x, ramBottom);
                    context.closePath();
                    const grad = context.createLinearGradient(0, ramTop, 0, ramBottom);
                    grad.addColorStop(0, 'rgba(56,189,248,.18)');
                    grad.addColorStop(1, 'rgba(56,189,248,0)');
                    context.fillStyle = grad;
                    context.fill();
                }
                ramSegment = [];
            };

            let previousRam = null;
            visible.forEach((p) => {
                const val = getRamPct(p);
                const threshold = gapLimit ?? (p.timestamp <= end - 300 ? 25 : 3);
                const gap = previousRam && p.timestamp - previousRam.timestamp > threshold;
                if (gap || !Number.isFinite(val)) flushRam();
                if (Number.isFinite(val)) {
                    const x = left + ((p.timestamp - start) / windowDuration) * (right - left);
                    const y = ramBottom - (Math.max(0, Math.min(100, val)) / 100) * (ramBottom - ramTop);
                    ramSegment.push({ x, y });
                }
                previousRam = { timestamp: p.timestamp, val };
            });
            flushRam();
        }

        if (this.hover !== null && visible.length) {
            const timestamp = start + ((this.hover - left) / (right - left)) * windowDuration;
            const point = visible.reduce((best, p) => Math.abs(p.timestamp - timestamp) < Math.abs(best.timestamp - timestamp) ? p : best);
            const x = left + ((point.timestamp - start) / windowDuration) * (right - left);

            context.strokeStyle = 'rgba(255,255,255,.25)';
            context.lineWidth = 1;
            context.beginPath();
            context.moveTo(x, cpuTop);
            context.lineTo(x, ramBottom);
            context.stroke();

            const isHost = this.options.type === 'host';
            const isStack = this.options.type === 'stack';
            const ptCpu = isHost ? point.host_cpu : isStack ? point.total_cpu : (point.cpu ?? point.host_cpu);
            const ptRam = isHost ? point.host_memory : isStack ? (point.total_memory / hostMemTotal * 100) : (point.memory ? point.memory / hostMemTotal * 100 : point.host_memory);
            const ptGpu = isHost ? point.host_gpu : isStack ? point.total_gpu : point.gpu;

            const ceiling = this.cpuCeiling || 10;
            if (Number.isFinite(ptCpu)) {
                const cpuY = cpuBottom - (Math.max(0, Math.min(ceiling, ptCpu)) / ceiling) * (cpuBottom - cpuTop);
                context.fillStyle = '#6382ff';
                context.beginPath();
                context.arc(x, cpuY, 3, 0, Math.PI * 2);
                context.fill();
            }
            if (Number.isFinite(ptGpu)) {
                const gpuY = cpuBottom - (Math.max(0, Math.min(ceiling, ptGpu)) / ceiling) * (cpuBottom - cpuTop);
                context.fillStyle = '#a78bfa';
                context.beginPath();
                context.arc(x, gpuY, 3, 0, Math.PI * 2);
                context.fill();
            }
            if (Number.isFinite(ptRam)) {
                const ramY = ramBottom - (Math.max(0, Math.min(100, ptRam)) / 100) * (ramBottom - ramTop);
                context.fillStyle = '#38bdf8';
                context.beginPath();
                context.arc(x, ramY, 2.5, 0, Math.PI * 2);
                context.fill();
            }

            this.showTooltip(point);
            this.tooltip.hidden = false;
            this.tooltip.style.left = `${Math.max(0, Math.min(width - this.tooltip.offsetWidth, x + 12))}px`;
        } else {
            this.tooltip.hidden = true;
        }
    }
}

window.HostHistoryChart = HistoryChart;
window.HistoryChart = HistoryChart;
