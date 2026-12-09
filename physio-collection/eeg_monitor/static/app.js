/* ================================================================
 * EEG 监控端 Web 前端逻辑
 * 与后端事件契约（见 plan）：
 *   S→C: initial_state | seat_update | log | connection_stats | server_status
 *   C→S: start_server  | stop_server  | select_seat
 * ================================================================ */

(function () {
    'use strict';

    // ---------- DOM 引用 ----------
    const $ = (id) => document.getElementById(id);
    const seatGrid   = $('seat-grid');
    const pageInfo   = $('page-info');
    const prevBtn    = $('prev-page-btn');
    const nextBtn    = $('next-page-btn');
    const statusLbl  = $('status-label');
    const connLbl    = $('connection-label');
    const startBtn   = $('start-btn');
    const stopBtn    = $('stop-btn');
    const seatInfo   = $('seat-info');
    const logBox     = $('log-box');
    const clearBtn   = $('clear-log-btn');
    const saveBtn    = $('save-log-btn');
    const timeLbl    = $('time-label');
    const banner     = $('conn-banner');

    // ---------- 全局状态 ----------
    const state = {
        rows: 5,
        columns: 6,
        seatsPerPage: 35,
        totalSeats: 35,
        maxLogLines: 1000,
        currentPage: 0,
        seatCache: {},        // { seat: {connected, alerts, address, last_active} }
        selectedSeat: null,
        serverRunning: null
    };

    // ---------- 工具 ----------
    function totalPages() {
        return Math.max(1, Math.ceil(state.totalSeats / state.seatsPerPage));
    }

    function addrToStr(addr) {
        if (!addr) return '未知';
        if (Array.isArray(addr) && addr.length >= 2) return addr[0] + ':' + addr[1];
        return String(addr);
    }

    function tsToTime(ts) {
        if (!ts) return '--';
        const d = new Date(ts * 1000);
        const pad = (n) => String(n).padStart(2, '0');
        return pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
    }

    // 根据 state 生成按钮的 class 与状态文本
    // 灰色=未连接  红色=设备佩戴异常/连接断开  绿色=佩戴正常
    function seatVisual(seatState) {
        if (!seatState) return { cls: '', text: '未连接' };
        if (seatState.connected) {
            const alerts = seatState.alerts || {};
            if (alerts && Object.keys(alerts).length > 0) {
                if (alerts.wear) return { cls: 'alert', text: '设备佩戴异常' };
                if (alerts.connection) return { cls: 'alert', text: '连接断开' };
                return { cls: 'alert', text: '报警' };
            }
            return { cls: 'connected', text: '佩戴正常' };
        }
        return { cls: '', text: '未连接' };
    }

    // ---------- 渲染：座位网格 ----------
    function renderSeatGrid() {
        // 设置 CSS Grid 列数
        seatGrid.style.setProperty('--cols', state.columns);

        const total = state.totalSeats;
        state.seatsPerPage = state.seatsPerPage || total;
        const pages = totalPages();
        if (state.currentPage >= pages) state.currentPage = pages - 1;
        if (state.currentPage < 0) state.currentPage = 0;

        pageInfo.textContent = '页面: ' + (state.currentPage + 1) + '/' + pages;
        prevBtn.disabled = (state.currentPage === 0);
        nextBtn.disabled = (state.currentPage >= pages - 1);

        const start = state.currentPage * state.seatsPerPage;
        const end = Math.min(start + state.seatsPerPage, total);

        // 清空并重建当前页
        seatGrid.innerHTML = '';
        for (let i = start + 1; i <= end; i++) {
            const seat = String(i);
            const seatState = state.seatCache[seat];
            const v = seatVisual(seatState);

            const cell = document.createElement('div');
            cell.className = 'seat-cell ' + v.cls;
            cell.setAttribute('data-seat', seat);

            const name = document.createElement('div');
            name.className = 'seat-name';
            name.textContent = '座位' + seat;

            const st = document.createElement('div');
            st.className = 'seat-status';
            st.textContent = v.text;

            cell.appendChild(name);
            cell.appendChild(st);
            cell.addEventListener('click', () => onSeatClick(seat));
            seatGrid.appendChild(cell);
        }
    }

    // 增量更新单个座位（seat_update 事件用）
    function updateSeatCell(seat, seatState) {
        state.seatCache[seat] = seatState;
        const cell = seatGrid.querySelector('.seat-cell[data-seat="' + seat + '"]');
        if (!cell) return; // 不在当前页
        const v = seatVisual(seatState);
        cell.className = 'seat-cell ' + v.cls;
        const st = cell.querySelector('.seat-status');
        if (st) st.textContent = v.text;
    }

    // ---------- 选中座位详情 ----------
    function onSeatClick(seat) {
        state.selectedSeat = seat;
        socket.emit('select_seat', { seat: seat });
        fetchSeatInfo(seat);
    }

    function fetchSeatInfo(seat) {
        fetch('/api/eeg/data?seat=' + encodeURIComponent(seat))
            .then((r) => r.json())
            .then((data) => renderSeatInfo(seat, data))
            .catch((err) => {
                seatInfo.textContent = '获取座位 ' + seat + ' 数据失败: ' + err;
            });
    }

    function renderSeatInfo(seat, data) {
        const lines = [];
        lines.push('=== 座位' + seat + '信息 ===');
        lines.push('');

        // 连接状态
        if (data.connected) {
            const v = seatVisual(data);
            lines.push('连接状态: 已连接');
            lines.push('佩戴状态: ' + v.text);
            lines.push('地址: ' + addrToStr(data.address));
            lines.push('最后活跃: ' + tsToTime(data.last_active));
        } else {
            lines.push('连接状态: 未连接');
        }

        // 数据信息
        const arr = data.data || [];
        if (arr.length > 0) {
            lines.push('');
            lines.push('=== 最近数据 (共' + arr.length + '条) ===');
            // 倒序，最新在前
            for (let i = arr.length - 1; i >= 0; i--) {
                const item = arr[i];
                const t = tsToTime(item.timestamp);
                lines.push('[' + t + '] 数据' + (arr.length - i) + ':');
                const d = item.data || {};
                for (const k of Object.keys(d)) {
                    lines.push('  ' + k + ': ' + d[k]);
                }
            }
        }

        // 报警
        const alerts = data.alerts || {};
        if (alerts && Object.keys(alerts).length > 0) {
            lines.push('');
            lines.push('=== 当前报警 ===');
            for (const k of Object.keys(alerts)) {
                const a = alerts[k] || {};
                lines.push(tsToTime(a.time) + ' ' + (a.message || k));
            }
        }

        seatInfo.textContent = lines.join('\n');
    }

    // ---------- 日志 ----------
    function appendLog(line, level) {
        const div = document.createElement('div');
        div.className = 'log-line level-' + (level || 'INFO');
        div.textContent = line;
        logBox.appendChild(div);
        // 超过 maxLogLines 时移除最早的
        while (logBox.childElementCount > state.maxLogLines) {
            logBox.removeChild(logBox.firstChild);
        }
        // 自动滚到底
        logBox.scrollTop = logBox.scrollHeight;
    }

    function clearLogs() {
        logBox.innerHTML = '';
    }

    function saveLogs() {
        const text = Array.from(logBox.querySelectorAll('.log-line'))
            .map((el) => el.textContent)
            .join('\n');
        const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        const ts = new Date();
        const pad = (n) => String(n).padStart(2, '0');
        a.href = url;
        a.download = 'log_' + ts.getFullYear() + pad(ts.getMonth() + 1) + pad(ts.getDate())
                    + '_' + pad(ts.getHours()) + pad(ts.getMinutes()) + pad(ts.getSeconds()) + '.txt';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
    }

    // ---------- 状态显示 ----------
    function setConnectionStats(connected, total) {
        connLbl.textContent = '连接: ' + connected + '/' + total;
    }

    function setServerStatus(running) {
        state.serverRunning = running;
        if (running) {
            statusLbl.textContent = '服务器状态: 运行中';
            statusLbl.className = 'running';
            startBtn.disabled = true;
            stopBtn.disabled = false;
        } else {
            statusLbl.textContent = '服务器状态: 已停止';
            statusLbl.className = 'stopped';
            startBtn.disabled = false;
            stopBtn.disabled = true;
        }
    }

    // ---------- 时间刷新 ----------
    function updateTime() {
        const d = new Date();
        const pad = (n) => String(n).padStart(2, '0');
        timeLbl.textContent = d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate())
                            + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
    }

    // ---------- Socket.IO 连接 ----------
    const socket = io({
        transports: ['websocket', 'polling'],
        reconnection: true,
        reconnectionDelay: 1000
    });

    socket.on('connect', () => {
        banner.classList.add('hidden');
    });

    socket.on('disconnect', () => {
        banner.classList.remove('hidden');
    });

    socket.on('connect_error', () => {
        banner.classList.remove('hidden');
    });

    socket.on('initial_state', (payload) => {
        // 配置
        const cfg = payload.config || {};
        if (cfg.rows)           state.rows = cfg.rows;
        if (cfg.columns)       state.columns = cfg.columns;
        if (cfg.seats_per_page) state.seatsPerPage = cfg.seats_per_page;
        if (cfg.total_seats)   state.totalSeats = cfg.total_seats;
        if (cfg.max_log_lines) state.maxLogLines = cfg.max_log_lines;

        // 座位缓存
        state.seatCache = {};
        const seats = payload.seats || [];
        seats.forEach((s) => {
            state.seatCache[s.seat] = s;
        });
        renderSeatGrid();

        // 日志
        logBox.innerHTML = '';
        const logs = payload.logs || [];
        logs.forEach((line) => {
            const m = /\[(ERROR|WARNING|INFO|DEBUG|ALERT)\]/.exec(line);
            appendLog(line, m ? m[1] : 'INFO');
        });

        // 状态
        const stats = payload.stats || {};
        setConnectionStats(stats.connected || 0, stats.total || state.totalSeats);

        const ss = payload.server_status || {};
        setServerStatus(!!ss.running);

        // 选中座位的详情自动刷新
        if (state.selectedSeat) fetchSeatInfo(state.selectedSeat);
    });

    socket.on('seat_update', (data) => {
        if (!data || !data.seat) return;
        updateSeatCell(data.seat, data);
        // 若当前选中此座位，刷新详情
        if (state.selectedSeat === data.seat) fetchSeatInfo(data.seat);
    });

    socket.on('log', (data) => {
        if (!data) return;
        appendLog(data.line || '', data.level || 'INFO');
    });

    socket.on('connection_stats', (data) => {
        if (!data) return;
        setConnectionStats(data.connected, data.total);
    });

    socket.on('server_status', (data) => {
        if (!data) return;
        setServerStatus(!!data.running);
    });

    // ---------- 控制按钮 ----------
    startBtn.addEventListener('click', () => {
        socket.emit('start_server', {});
    });

    stopBtn.addEventListener('click', () => {
        socket.emit('stop_server', {});
    });

    prevBtn.addEventListener('click', () => {
        if (state.currentPage > 0) {
            state.currentPage--;
            renderSeatGrid();
        }
    });

    nextBtn.addEventListener('click', () => {
        if (state.currentPage < totalPages() - 1) {
            state.currentPage++;
            renderSeatGrid();
        }
    });

    clearBtn.addEventListener('click', clearLogs);
    saveBtn.addEventListener('click', saveLogs);

    // ---------- 启动 ----------
    updateTime();
    setInterval(updateTime, 1000);

    // 服务器未连入前显示占位
    statusLbl.textContent = '服务器状态: 等待后端...';
    statusLbl.className = 'stopped';
    startBtn.disabled = true;
    stopBtn.disabled = true;
})();
