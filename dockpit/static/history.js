/* Unified history chart component: host, per-container and per-stack usage graphs.
 * Takes a series source, maintains short-history behavior (grows from left),
 * features smooth flowing animated sample insertion, and stops fetching when closed or hidden.
 */

function formatBytes(bytes) {
    if (!bytes || bytes <= 0 || !Number.isFinite(bytes)) return '0 B';
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    const i = Math.floor(Math.log(bytes) / Math.log(1024));
    return `${(bytes / Math.pow(1024, i)).toFixed(i > 1 ? 1 : 0)} ${units[i] || 'B'}`;
}

const STACK_PALETTE = [
    { stroke: '#818cf8', fill: 'rgba(129, 140, 248, 0.40)', dimFill: 'rgba(129, 140, 248, 0.08)' },
    { stroke: '#34d399', fill: 'rgba(52, 211, 153, 0.40)', dimFill: 'rgba(52, 211, 153, 0.08)' },
    { stroke: '#fbbf24', fill: 'rgba(251, 191, 36, 0.40)', dimFill: 'rgba(251, 191, 36, 0.08)' },
    { stroke: '#38bdf8', fill: 'rgba(56, 189, 248, 0.40)', dimFill: 'rgba(56, 189, 248, 0.08)' },
    { stroke: '#f43f5e', fill: 'rgba(244, 63, 94, 0.40)', dimFill: 'rgba(244, 63, 94, 0.08)' },
    { stroke: '#a78bfa', fill: 'rgba(167, 139, 250, 0.40)', dimFill: 'rgba(167, 139, 250, 0.08)' },
    { stroke: '#2dd4bf', fill: 'rgba(45, 212, 191, 0.40)', dimFill: 'rgba(45, 212, 191, 0.08)' },
    { stroke: '#fb923c', fill: 'rgba(251, 146, 60, 0.40)', dimFill: 'rgba(251, 146, 60, 0.08)' }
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

        // Smooth flowing animation state
        this.currentTime = null;
        this.prevTime = null;
        this.targetTime = null;
        this.prevPoint = null;
        this.targetPoint = null;
        this.cpuCeiling = 10;

        tooltip.innerHTML = '<time class="history-time"></time><div class="history-tooltip-row"><span class="history-cpu-label">CPU</span><strong class="history-cpu-value"></strong><span class="history-cpu-percent"></span></div><div class="history-tooltip-row"><span>RAM</span><strong class="history-ram-value"></strong><span class="history-ram-percent"></span></div><div class="history-breakdown"></div>';
        this.tooltipFields = Object.fromEntries(['time','cpu-value','cpu-percent','ram-value','ram-percent'].map(key => [key, tooltip.querySelector(`.history-${key}`)]));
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

        // Bind range buttons if panel is provided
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
        this.range = seconds;
        this.cursor = 0;
        this.prevTime = null;
        this.targetTime = null;
        this.prevPoint = null;
        this.targetPoint = null;
        if (this.points.length) {
            this.currentTime = this.points[this.points.length - 1].timestamp;
        }
        const selector = this.options.panel ? this.options.panel.querySelectorAll('[data-range]') : document.querySelectorAll('.history-panel:not(.container-history-panel):not(.stack-history-panel) [data-range]');
        selector.forEach(el => el.setAttribute('aria-pressed', Number(el.dataset.range) === seconds));
        this.updateStatus();
        this.draw(1);
        this.fetch();
    }

    updateStatus() {
        const rangeLabels = { 300: '5 minutes', 900: '15 minutes', 3600: '1 hour' };
        const label = rangeLabels[this.range] || `${Math.round(this.range / 60)}m`;
        if (!this.status) return;
        if (!this.points.length) {
            this.status.textContent = `Collecting samples… (range: ${label})`;
            return;
        }
        const earliest = this.points[0].timestamp;
        const latest = (this.currentTime != null) ? this.currentTime : this.points[this.points.length - 1].timestamp;
        const dataSpan = Math.max(0, latest - earliest);
        if (dataSpan < this.range) {
            const mins = Math.floor(dataSpan / 60);
            const secs = Math.round(dataSpan % 60);
            const spanText = mins > 0 ? `${mins}m ${secs}s` : `${secs}s`;
            this.status.textContent = `Last ${spanText} · range ${label}`;
        } else {
            this.status.textContent = `Showing last ${label}`;
        }
    }

    start() {
        this.stop();
        this.fetch();
        const cadence = this.options.type === 'host' ? 1000 : 2000;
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
        if (this.options.type === 'host') {
            const cutoff = now - 300;
            const buckets = new Map();
            const recent = [];
            for (const point of this.points) {
                if (point.timestamp < now - 3600) continue;
                if (point.timestamp > cutoff) { recent.push(point); continue; }
                const timestamp = Math.floor(point.timestamp / 10) * 10;
                if (!buckets.has(timestamp)) buckets.set(timestamp, { timestamp, sums: [0, 0], counts: [0, 0] });
                const bucket = buckets.get(timestamp);
                ['host_cpu', 'host_memory'].forEach((key, i) => {
                    if (Number.isFinite(point[key])) {
                        const weight = point.counts?.[i] ?? 1;
                        bucket.sums[i] += point[key] * weight;
                        bucket.counts[i] += weight;
                    }
                });
            }
            const coarse = [...buckets.values()].slice(-330).map(b => ({
                timestamp: b.timestamp,
                counts: b.counts,
                host_cpu: b.counts[0] ? b.sums[0] / b.counts[0] : null,
                host_memory: b.counts[1] ? b.sums[1] / b.counts[1] : null
            }));
            this.points = coarse.concat(recent.slice(-300));
        } else {
            // Container or Stack: backend already tiered into 5m recent + 20s coarse.
            // Deduplicate timestamps and retain points within 3600s
            const seen = new Set();
            const filtered = [];
            for (let i = this.points.length - 1; i >= 0; i--) {
                const p = this.points[i];
                if (p.timestamp < now - 3600) break;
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
                url = `/api/history?since=${this.cursor}`;
            }
            let response = await fetch(url, { signal: abort.signal });
            if (!response.ok && this.options.type === 'stack') {
                // If queryName failed, try alternative casing (e.g. lowercase vs original)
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
                if (lastExisting && newLast && newLast.timestamp > lastExisting.timestamp) {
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

    // Fritsch–Carlson tangents keep every cubic within its neighboring sample values.
    curve(context, points) {
        if (!points.length) return;
        context.moveTo(points[0].x, points[0].y);
        if (points.length < 2) return;
        const slopes = points.slice(1).map((p, i) => (p.y - points[i].y) / (p.x - points[i].x));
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

        this.tooltipFields.time.textContent = new Date(point.timestamp * 1000).toLocaleTimeString();
        if (this.breakdownEl) this.breakdownEl.innerHTML = '';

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

            if (point.by_container && this.breakdownEl) {
                const cNames = Object.keys(point.by_container).sort((a, b) => (point.by_container[b].cpu || 0) - (point.by_container[a].cpu || 0));
                this.breakdownEl.innerHTML = `
                    <div style="border-top:1px solid rgba(255,255,255,0.08);margin-top:6px;padding-top:4px;">
                        ${cNames.map(cName => {
                            const c = point.by_container[cName];
                            return `<div class="history-tooltip-row" style="font-size:11px;grid-template-columns:minmax(0,1fr) auto auto;gap:8px;">
                                <span class="truncate" style="color:var(--text);">${cName}</span>
                                <strong style="color:var(--accent);">${(c.cpu || 0).toFixed(1)}%</strong>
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
                windowDuration = Math.min(this.range, Math.max(60, dataSpan));
                start = earliest;
                end = earliest + windowDuration;
            }
        }

        // Build continuous visible points: smoothly interpolate the trailing active point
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
                    by_container: byContainer
                });
            } else if (this.options.type === 'host') {
                const prevCpu = this.prevPoint.host_cpu;
                const targetCpu = this.targetPoint.host_cpu;
                const prevMem = this.prevPoint.host_memory;
                const targetMem = this.targetPoint.host_memory;
                visible.push({
                    timestamp: tCurr,
                    host_cpu: Number.isFinite(prevCpu) && Number.isFinite(targetCpu) ? prevCpu + (targetCpu - prevCpu) * progress : (targetCpu ?? prevCpu),
                    host_memory: Number.isFinite(prevMem) && Number.isFinite(targetMem) ? prevMem + (targetMem - prevMem) * progress : (targetMem ?? prevMem)
                });
            } else {
                const prevCpu = this.prevPoint.cpu;
                const targetCpu = this.targetPoint.cpu;
                const prevMem = this.prevPoint.memory;
                const targetMem = this.targetPoint.memory;
                visible.push({
                    timestamp: tCurr,
                    cpu: Number.isFinite(prevCpu) && Number.isFinite(targetCpu) ? prevCpu + (targetCpu - prevCpu) * progress : (targetCpu ?? prevCpu),
                    memory: Number.isFinite(prevMem) && Number.isFinite(targetMem) ? prevMem + (targetMem - prevMem) * progress : (targetMem ?? prevMem)
                });
            }
        } else {
            visible = this.points.filter(p => p.timestamp >= start && p.timestamp <= end);
        }

        // Layout proportions: CPU row is ~70%, RAM row is a slim strip
        const cpuTop = 10;
        const cpuHeight = Math.max(50, Math.round((height - 34) * 0.70));
        const cpuBottom = cpuTop + cpuHeight;
        const ramTop = cpuBottom + 10;
        const ramBottom = height - 10;
        const ramHeight = ramBottom - ramTop;

        const hostMemTotal = this.capacity.memory_bytes || 1;

        if (this.options.type === 'stack') {
            // STACK MODE: Stacked area per container
            const allContainers = this.containers.length ? [...this.containers] : [...new Set(visible.flatMap(p => Object.keys(p.by_container || {})))].sort();
            
            // Calculate max CPU across visible points for ceiling auto-scaling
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
            else rawCeiling = 10;

            if (!this.cpuCeiling || rawCeiling > this.cpuCeiling) {
                this.cpuCeiling = rawCeiling;
            } else if (rawCeiling < this.cpuCeiling && maxCpu < this.cpuCeiling * 0.75) {
                this.cpuCeiling = rawCeiling;
            }
            const cpuCeiling = this.cpuCeiling;

            // CPU Grid lines
            context.strokeStyle = 'rgba(255,255,255,.05)';
            context.lineWidth = 1;
            const cpuSteps = cpuCeiling <= 25 ? [10] : cpuCeiling <= 50 ? [25] : [cpuCeiling * 0.25, cpuCeiling * 0.5, cpuCeiling * 0.75];
            for (const step of cpuSteps) {
                const y = cpuBottom - (step / cpuCeiling) * (cpuBottom - cpuTop);
                context.beginPath(); context.moveTo(left, y); context.lineTo(right, y); context.stroke();
            }
            context.beginPath(); context.moveTo(left, cpuTop); context.lineTo(right, cpuTop); context.stroke();
            context.beginPath(); context.moveTo(left, cpuBottom); context.lineTo(right, cpuBottom); context.stroke();

            context.fillStyle = 'rgba(255,255,255,.35)';
            context.font = '10px ui-monospace, SFMono-Regular, monospace';
            context.fillText(`${cpuCeiling}%`, left + 4, cpuTop + 10);
            context.fillText('CPU (stacked)', left + 4, cpuBottom - 5);

            // RAM Grid lines
            context.beginPath(); context.moveTo(left, ramTop); context.lineTo(right, ramTop); context.stroke();
            context.beginPath(); context.moveTo(left, ramBottom); context.lineTo(right, ramBottom); context.stroke();

            const latestPt = visible[visible.length - 1];
            const currentTotalRamPct = latestPt ? (latestPt.total_memory / hostMemTotal * 100) : null;
            context.fillText(currentTotalRamPct != null ? `RAM ${currentTotalRamPct.toFixed(1)}%` : 'RAM (stacked)', left + 4, ramTop + 10);

            // Compute stacking layers for visible points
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
                        const cRamBytes = cData.memory || 0;
                        const cRamPct = (cRamBytes / hostMemTotal) * 100;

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

                    // Draw CPU band
                    context.beginPath();
                    context.moveTo(cpuTops[0].x, cpuTops[0].y1);
                    for (let i = 1; i < cpuTops.length; i++) context.lineTo(cpuTops[i].x, cpuTops[i].y1);
                    for (let i = cpuTops.length - 1; i >= 0; i--) context.lineTo(cpuTops[i].x, cpuTops[i].y0);
                    context.closePath();

                    context.fillStyle = isHighlighted ? color.fill.replace('0.40', '0.75') : isAnyHighlighted ? color.dimFill : color.fill;
                    context.fill();
                    context.strokeStyle = isHighlighted ? color.stroke : isAnyHighlighted ? 'transparent' : color.stroke;
                    context.lineWidth = isHighlighted ? 2 : 1;
                    context.stroke();

                    // Draw RAM band
                    context.beginPath();
                    context.moveTo(ramTops[0].x, ramTops[0].y1);
                    for (let i = 1; i < ramTops.length; i++) context.lineTo(ramTops[i].x, ramTops[i].y1);
                    for (let i = ramTops.length - 1; i >= 0; i--) context.lineTo(ramTops[i].x, ramTops[i].y0);
                    context.closePath();

                    context.fillStyle = isHighlighted ? color.fill.replace('0.40', '0.75') : isAnyHighlighted ? color.dimFill : color.fill;
                    context.fill();
                    context.strokeStyle = isHighlighted ? color.stroke : isAnyHighlighted ? 'transparent' : color.stroke;
                    context.lineWidth = isHighlighted ? 2 : 1;
                    context.stroke();
                });
            }
        } else {
            // HOST or CONTAINER MODE: Single series with curves & memory limit dotted line
            const isHost = this.options.type === 'host';
            const getCpuVal = p => isHost ? p.host_cpu : p.cpu;
            const getRamPct = p => isHost ? p.host_memory : (Number.isFinite(p.memory) ? (p.memory / hostMemTotal * 100) : null);

            // Display-only smoothing for CPU (3-sample moving average)
            const smoothedCpu = visible.map((p, i) => {
                const val = getCpuVal(p);
                if (!Number.isFinite(val)) return null;
                let sum = val, count = 1;
                if (i > 0) {
                    const prev = getCpuVal(visible[i - 1]);
                    if (Number.isFinite(prev) && Math.abs(p.timestamp - visible[i - 1].timestamp) <= 3) {
                        sum += prev; count++;
                    }
                }
                if (i < visible.length - 1) {
                    const next = getCpuVal(visible[i + 1]);
                    if (Number.isFinite(next) && Math.abs(visible[i + 1].timestamp - p.timestamp) <= 3) {
                        sum += next; count++;
                    }
                }
                return sum / count;
            });

            // CPU Auto-scaling ceiling with hysteresis
            let maxCpu = 0;
            for (const val of smoothedCpu) {
                if (val != null && val > maxCpu) maxCpu = val;
            }
            let rawCeiling = 10;
            if (maxCpu > 100) rawCeiling = Math.ceil(maxCpu / 50) * 50;
            else if (maxCpu > 50) rawCeiling = 100;
            else if (maxCpu > 25) rawCeiling = 50;
            else if (maxCpu > 10) rawCeiling = 25;
            else rawCeiling = 10;

            if (!this.cpuCeiling || rawCeiling > this.cpuCeiling) {
                this.cpuCeiling = rawCeiling;
            } else if (rawCeiling < this.cpuCeiling && maxCpu < this.cpuCeiling * 0.75) {
                this.cpuCeiling = rawCeiling;
            }
            const cpuCeiling = this.cpuCeiling;

            // CPU grid lines & ceiling label
            context.strokeStyle = 'rgba(255,255,255,.05)';
            context.lineWidth = 1;
            const cpuSteps = cpuCeiling === 100 ? [25, 50, 75] : cpuCeiling === 50 ? [25] : cpuCeiling === 25 ? [10] : [5];
            for (const step of cpuSteps) {
                const y = cpuBottom - (step / cpuCeiling) * (cpuBottom - cpuTop);
                context.beginPath(); context.moveTo(left, y); context.lineTo(right, y); context.stroke();
            }
            context.beginPath(); context.moveTo(left, cpuTop); context.lineTo(right, cpuTop); context.stroke();
            context.beginPath(); context.moveTo(left, cpuBottom); context.lineTo(right, cpuBottom); context.stroke();

            context.fillStyle = 'rgba(255,255,255,.35)';
            context.font = '10px ui-monospace, SFMono-Regular, monospace';
            context.fillText(`${cpuCeiling}%`, left + 4, cpuTop + 10);
            context.fillText('CPU', left + 4, cpuBottom - 5);

            // Render CPU Curve
            let cpuSegment = [];
            const flushCpu = () => {
                if (!cpuSegment.length) return;
                context.beginPath();
                this.curve(context, cpuSegment);
                context.strokeStyle = '#818cf8';
                context.lineWidth = 1.75;
                context.lineJoin = 'round';
                context.lineCap = 'round';
                context.stroke();

                if (cpuSegment.length > 1) {
                    context.lineTo(cpuSegment[cpuSegment.length - 1].x, cpuBottom);
                    context.lineTo(cpuSegment[0].x, cpuBottom);
                    context.closePath();
                    const grad = context.createLinearGradient(0, cpuTop, 0, cpuBottom);
                    grad.addColorStop(0, 'rgba(129,140,248,.20)');
                    grad.addColorStop(1, 'rgba(129,140,248,0)');
                    context.fillStyle = grad;
                    context.fill();
                }
                cpuSegment = [];
            };

            let previousCpu = null;
            visible.forEach((p, i) => {
                const val = smoothedCpu[i];
                const gap = previousCpu && p.timestamp - previousCpu.timestamp > (p.timestamp <= end - 300 ? 25 : 3);
                if (gap || val == null) flushCpu();
                if (val != null) {
                    const x = left + ((p.timestamp - start) / windowDuration) * (right - left);
                    const y = cpuBottom - (Math.max(0, Math.min(cpuCeiling, val)) / cpuCeiling) * (cpuBottom - cpuTop);
                    cpuSegment.push({ x, y });
                }
                previousCpu = { timestamp: p.timestamp, val };
            });
            flushCpu();

            // RAM row grid & labels
            context.strokeStyle = 'rgba(255,255,255,.05)';
            context.beginPath(); context.moveTo(left, ramTop); context.lineTo(right, ramTop); context.stroke();
            context.beginPath(); context.moveTo(left, ramBottom); context.lineTo(right, ramBottom); context.stroke();

            const latestRamPoint = [...visible].reverse().find(p => Number.isFinite(getRamPct(p)));
            const currentRam = latestRamPoint ? getRamPct(latestRamPoint) : null;
            context.fillStyle = 'rgba(255,255,255,.35)';
            context.font = '10px ui-monospace, SFMono-Regular, monospace';
            context.fillText(currentRam != null ? `RAM ${currentRam.toFixed(1)}%` : 'RAM 0–100%', left + 4, ramTop + 10);

            // Container Memory Limit dotted line (if container has custom limit)
            if (!isHost && this.capacity?.has_custom_limit && this.capacity?.mem_limit_bytes && hostMemTotal > 0) {
                const limitPct = (this.capacity.mem_limit_bytes / hostMemTotal) * 100;
                if (limitPct > 0 && limitPct <= 100) {
                    const yLimit = ramBottom - (limitPct / 100) * (ramBottom - ramTop);
                    context.save();
                    context.strokeStyle = 'rgba(239, 68, 68, 0.75)';
                    context.lineWidth = 1.5;
                    context.setLineDash([4, 4]);
                    context.beginPath();
                    context.moveTo(left, yLimit);
                    context.lineTo(right, yLimit);
                    context.stroke();
                    context.fillStyle = 'rgba(239, 68, 68, 0.85)';
                    context.fillText(`Limit ${formatBytes(this.capacity.mem_limit_bytes)}`, right - 80, yLimit - 3);
                    context.restore();
                }
            }

            // Render RAM Curve
            let ramSegment = [];
            const flushRam = () => {
                if (!ramSegment.length) return;
                context.beginPath();
                this.curve(context, ramSegment);
                context.strokeStyle = '#858791';
                context.lineWidth = 1.25;
                context.lineJoin = 'round';
                context.lineCap = 'round';
                context.stroke();

                if (ramSegment.length > 1) {
                    context.lineTo(ramSegment[ramSegment.length - 1].x, ramBottom);
                    context.lineTo(ramSegment[0].x, ramBottom);
                    context.closePath();
                    const grad = context.createLinearGradient(0, ramTop, 0, ramBottom);
                    grad.addColorStop(0, 'rgba(133,135,145,.18)');
                    grad.addColorStop(1, 'rgba(133,135,145,0)');
                    context.fillStyle = grad;
                    context.fill();
                }
                ramSegment = [];
            };

            let previousRam = null;
            visible.forEach((p, i) => {
                const val = getRamPct(p);
                const gap = previousRam && p.timestamp - previousRam.timestamp > (p.timestamp <= end - 300 ? 25 : 3);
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

        // Shared hover crosshair across both rows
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

            const ceiling = this.cpuCeiling || 10;
            if (Number.isFinite(ptCpu)) {
                const cpuY = cpuBottom - (Math.max(0, Math.min(ceiling, ptCpu)) / ceiling) * (cpuBottom - cpuTop);
                context.fillStyle = '#818cf8';
                context.beginPath();
                context.arc(x, cpuY, 3, 0, Math.PI * 2);
                context.fill();
            }
            if (Number.isFinite(ptRam)) {
                const ramY = ramBottom - (Math.max(0, Math.min(100, ptRam)) / 100) * (ramBottom - ramTop);
                context.fillStyle = '#858791';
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

// Preserve backward compatibility
window.HostHistoryChart = HistoryChart;
window.HistoryChart = HistoryChart;
