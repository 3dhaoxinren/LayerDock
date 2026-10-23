(() => {
    "use strict";
    const { t } = window.LayerDockI18n;
    const icons = {
        printer: '<path d="M6 9V3h12v6M6 18H4V9h16v9h-2M6 14h12v7H6zM17 12h.01"/>',
        layers: '<path d="m12 3 9 5-9 5-9-5 9-5ZM3 12l9 5 9-5M3 16l9 5 9-5"/>',
        folder: '<path d="M3 7V4h6l2 3h10v13H3z"/>',
        activity: '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
        arrow: '<path d="M5 12h14m-5-5 5 5-5 5"/>',
        moon: '<path d="M20 15A9 9 0 0 1 9 4a9 9 0 1 0 11 11Z"/>',
        sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/>',
        link: '<path d="m10 13 4-4M8 16l-1 1a4 4 0 0 1-6-6l5-5a4 4 0 0 1 6 0m0 12a4 4 0 0 0 6 0l5-5a4 4 0 0 0-6-6l-1 1" transform="translate(1 0) scale(.9)"/>',
        upload: '<path d="M12 16V3m-5 5 5-5 5 5M4 15v6h16v-6"/>',
        search: '<circle cx="10" cy="10" r="6"/><path d="m15 15 6 6"/>',
        refresh: '<path d="M20 7v5h-5M4 17v-5h5M5 8a8 8 0 0 1 13-3l2 3M4 16l2 3a8 8 0 0 0 13-3"/>',
        shield: '<path d="m12 3 8 3v6c0 5-8 9-8 9s-8-4-8-9V6zM8 12l3 3 5-6"/>',
        cube: '<path d="m12 2 9 5v10l-9 5-9-5V7zM3 7l9 5 9-5M12 12v10M8 4l9 5"/>',
        edit: '<path d="m4 16-1 5 5-1L21 7l-4-4ZM14 6l4 4"/>',
        trash: '<path d="M3 6h18M8 6V3h8v3M5 6l1 15h12l1-15M10 10v7m4-7v7"/>',
        play: '<path d="m8 4 12 8-12 8z"/>',
        pause: '<path d="M6 4h4v16H6zm8 0h4v16h-4z"/>',
        stop: '<rect x="5" y="5" width="14" height="14" rx="1"/>',
        settings: '<path d="M4 6h16M4 12h16M4 18h16M8 3v6m8 0v6m-6 0v6"/>',
        info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v6m0-10h.01"/>',
        close: '<path d="m6 6 12 12M6 18 18 6"/>',
        check: '<path d="m5 12 4 4L19 6"/>',
        file: '<path d="M5 3h9l5 5v13H5zM14 3v5h5M8 12h8m-8 4h6"/>',
        chevron: '<path d="m9 6 6 6-6 6"/>',
        camera: '<rect x="3" y="6" width="13" height="13" rx="2"/><path d="m16 10 5-3v11l-5-3M7 3h5"/>',
    };
    const $ = (id) => document.getElementById(id);
    const svg = (name) => `<svg viewBox="0 0 24 24" aria-hidden="true">${icons[name] || icons.file}</svg>`;
    function paintIcons(root = document) {
        root.querySelectorAll("[data-icon]").forEach((e) => {
            // nosec: XSS — fixed SVG/template; all external text fields use esc().
            e.innerHTML = svg(e.dataset.icon);
        });
    }
    paintIcons();
    const text = (id, value) => {
        const node = $(id), next = String(value ?? "—");
        if (node.textContent !== next)
            node.textContent = next;
    };
    const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
    })[c]);
    const size = (value) => {
        if (value === null)
            return t("未提供");
        let n = Number(value) || 0;
        for (const unit of ["B", "KB", "MB", "GB"]) {
            if (n < 1024 || unit === "GB")
                return `${unit === "B" ? n.toFixed(0) : n.toFixed(1)} ${unit}`;
            n /= 1024;
        }
    };
    const fileExtension = (name) => String(name || "").match(/\.[a-z0-9]+$/i)?.[0] || "";
    const printerIdle = () => state.printer_activity?.idle === true;
    const localModelImage = (value) => typeof value === "string" && value.length < 2000000
        && /^data:image\/png;base64,[A-Za-z0-9+/=]+$/.test(value);
    function renderModelImage(id, fallbackId) {
        const img = $(id), valid = localModelImage(state.model_image);
        if (valid && img.getAttribute("src") !== state.model_image)
            img.src = state.model_image;
        if (!valid)
            img.removeAttribute("src");
        img.alt = valid ? state.model : "";
        img.hidden = !valid;
        $(fallbackId).hidden = valid;
    }
    const labels = {
        device: "设备概览",
        files: "切片文件",
        automation: "自动传输",
        activity: "活动记录",
    };
    let state = {
        connection: "offline",
        files: [],
        activity: [],
        queue: [],
        status: {},
        transfer: {},
        files_state: "idle",
    }, page = window.MARS_CONFIG?.page || "device", selected = null, revision = -1, fileSignature = "", previewVersion = 0, polling = false, working = new Set(), toastTimer = null, monitorDirty = false;
    let pollTimer = null, booted = false, windowVisible = true, activitySignature = "", queueSignature = "";
    let previewPending = null, previewRunning = false;
    let fleetSignature = "", rulesSignature = "", editingRule = "";
    let bindingMode = 'single', poolTargets = new Set();
    const modelKey = value => String(value || '').toLowerCase().replace(/[^a-z0-9]/g, '').replace(/^elegoo/, '');
    const selectedPool = () => (state.printers || []).filter(p => poolTargets.has(p.ip));
    let overviewFleetSignature = '', discoverySignature = '';
    let cameraWanted = false, cameraSession = 0, cameraTimer = null, cameraRevision = -1, cameraOperations = 0;
    let filesRevision = -1;
    let inspectorSignature = '';
    let historySignature = '', deviceToolsIP = '';
    const imageCache = new Map();
    const fleetImages = new Map();
    function machineVisual(device) {
        const visual = document.createElement('span');
        visual.className = 'machine-visual';
        visual.dataset.machineImage = device.model;
        const paint = (node, value) => {
            node.replaceChildren();
            if (localModelImage(value)) {
                const img = document.createElement('img');
                img.src = value;
                img.alt = '';
                img.width = 56;
                img.height = 64;
                node.append(img);
            }
            else {
                // nosec: XSS — fixed local SVG icon.
                node.innerHTML = svg('printer');
            }
        };
        paint(visual, fleetImages.get(device.model));
        if (!fleetImages.has(device.model)) {
            fleetImages.set(device.model, '');
            api('printer_image', { ip: device.ip }).then(value => {
                const safe = localModelImage(value) ? value : '';
                if (fleetImages.size > 128)
                    fleetImages.delete(fleetImages.keys().next().value);
                fleetImages.set(device.model, safe);
                document.querySelectorAll('[data-machine-image]').forEach(node => {
                    if (node.dataset.machineImage === device.model)
                        paint(node, safe);
                });
            }).catch(() => { });
        }
        return visual;
    }
    async function api(command, payload = {}) {
        if (!window.pywebview?.api)
            throw Error(t("桌面组件尚未就绪"));
        const reply = await window.pywebview.api.dispatch(command, payload);
        if (!reply.ok)
            throw Error(reply.error || t("操作失败"));
        return reply.data;
    }
    function notify(message, error = false) {
        const toast = $("toast");
        toast.textContent = message;
        toast.classList.toggle("error", error);
        toast.hidden = false;
        clearTimeout(toastTimer);
        toastTimer = setTimeout(() => (toast.hidden = true), error ? 6500 : 3000);
    }
    const visible = () => windowVisible && !document.hidden;
    function resumeView() {
        if (!visible() && cameraWanted)
            toggleCamera(false);
        if (visible())
            render();
        poll();
    }
    window.MarsUI = { notify, setVisible(value) { windowVisible = value; resumeView(); } };
    document.addEventListener("visibilitychange", resumeView);
    function route(next) {
        if (!labels[next])
            return;
        if (next !== 'device' && cameraWanted)
            toggleCamera(false);
        page = next;
        document
            .querySelectorAll(".page")
            .forEach((e) => (e.hidden = e.id !== `page-${next}`));
        document
            .querySelectorAll(".nav-item")
            .forEach((e) => e.classList.toggle("active", e.dataset.page === next));
        text("breadcrumb", t(labels[next]));
    }
    document
        .querySelectorAll("[data-page]")
        .forEach((e) => e.addEventListener("click", () => route(e.dataset.page)));
    route(page);
    let theme = "light";
    try {
        theme = localStorage.getItem("marsdesk-theme") || "light";
    }
    catch { }
    function setTheme(value) {
        theme = value;
        document.documentElement.dataset.theme = theme;
        $("theme-toggle").setAttribute("aria-checked", theme === "dark");
        try {
            localStorage.setItem("marsdesk-theme", theme);
        }
        catch { }
    }
    setTheme(theme);
    $("theme-toggle").onclick = () => action("theme", null, async () => {
        const next = theme === "light" ? "dark" : "light";
        await api("theme", { theme: next });
        setTheme(next);
    });
    document.addEventListener("click", (e) => {
        if (e.target.closest("a"))
            e.preventDefault();
    });
    document.addEventListener("dragover", (e) => e.preventDefault());
    document.addEventListener("drop", (e) => e.preventDefault());
    document
        .querySelectorAll("[data-close]")
        .forEach((e) => (e.onclick = () => $(e.dataset.close).close()));
    async function action(key, button, operation) {
        if (working.has(key))
            return;
        working.add(key);
        if (button)
            button.disabled = true;
        try {
            return await operation();
        }
        catch (e) {
            notify(e.message, true);
        }
        finally {
            working.delete(key);
            if (button)
                button.disabled = false;
            await poll();
            updateActions();
        }
    }
    function openConnection() {
        text("connection-error", "");
        $("printer-ip").value = state.ip || "";
        $("connection-model").value = state.model_hint || "";
        $("connection-dialog").showModal();
        $("printer-ip").focus();
    }
    async function switchDevice(ip) {
        const saved = (state.printers || []).find((p) => p.ip === ip);
        const device = saved || (state.discovered_printers || []).find((p) => p.ip === ip);
        if (!device)
            return;
        if (cameraWanted)
            await toggleCamera(false);
        await action("connect", $("device-switch"), async () => {
            if (!saved)
                await api('add_printers', { ips: [ip] });
            await api("connect", { ip, model_hint: device.model_hint || "" });
            notify(t("已切换至 {0}", device.model));
        });
    }
    $("device-switch").onchange = () => switchDevice($("device-switch").value);
    function renderOverviewFleet() {
        const found = state.discovered_printers || [], saved = state.printers || [];
        const devices = [...found, ...saved.filter(p => !found.some(d => d.ip === p.ip))];
        const scanning = state.discovery_state === 'scanning';
        const signature = JSON.stringify([devices, state.discovery_state, state.discovery_error,
            state.discovery_time, state.filtered_devices, state.ip, state.connection]);
        $('overview-scan').disabled = scanning || working.has('discover');
        $('discover').disabled = scanning || working.has('discover');
        text('overview-scan-label', scanning ? t("扫描中\u2026") : t("重新扫描"));
        if (signature === overviewFleetSignature)
            return;
        overviewFleetSignature = signature;
        text('overview-fleet-count', devices.length);
        const filtered = state.filtered_devices ? t(" \u00B7 已过滤 {0} 台 FDM", state.filtered_devices) : '';
        text('overview-scan-status', scanning ? t("正在扫描局域网\uFF0C请稍候\u2026") : state.discovery_state === 'error'
            ? t("扫描失败\uFF1A{0}\u3002可重新扫描或手动连接\u3002", state.discovery_error) : state.discovery_state === 'ready' ? t("本次发现 {0} 台 \u00B7 {1}{2}", found.length, state.discovery_time, filtered) : t("启动后自动扫描局域网\u3002"));
        $('overview-fleet-empty').hidden = devices.length > 0;
        text('overview-fleet-empty', scanning ? t("正在查找同一局域网内的打印机\u2026") : t("暂未发现打印机\uFF0C请确认设备已联网\uFF0C或在连接设置中输入 IP\u3002"));
        $('overview-devices').replaceChildren();
        devices.forEach(device => {
            const seen = found.some(d => d.ip === device.ip);
            const current = device.ip === state.ip;
            const online = current && state.connection === 'online';
            const pending = current && ['connecting', 'reconnecting'].includes(state.connection);
            const label = online ? t("已连接") : pending ? t("连接中") : seen ? t("本次发现") : scanning ? t("等待扫描") : state.discovery_state === 'ready' ? t("本次未发现") : t("已保存");
            const card = document.createElement('button');
            card.type = 'button';
            card.className = 'overview-device';
            card.dataset.ip = device.ip;
            card.dataset.unsupported = String(device.supported === false);
            card.classList.toggle('selected', online);
            card.classList.toggle('discovered', seen || online);
            card.setAttribute('aria-pressed', String(online));
            // nosec: XSS — discovered/saved device text is escaped; icon is fixed.
            card.innerHTML = `<span class="overview-device-copy"><strong>${esc(device.model)}</strong><span class="machine-ip">${esc(device.ip)}</span><small><i class="dot"></i>${esc(label)}</small></span><span class="overview-device-action">${device.supported === false ? t("暂未适配") : online ? t("当前查看") : pending ? t("请稍候") : t("连接")}${svg('chevron')}</span>`;
            card.prepend(machineVisual(device));
            card.onclick = () => { if (!online)
                switchDevice(device.ip); };
            $('overview-devices').append(card);
        });
    }
    function renderFleet() {
        const devices = state.printers || [];
        const signature = JSON.stringify([devices, state.ip, state.connection, state.monitor_rules]);
        if (signature === fleetSignature)
            return;
        fleetSignature = signature;
        const target = $("monitor-target").value;
        $("device-switch").replaceChildren(new Option(t("选择打印机"), ""));
        $("monitor-target").replaceChildren(new Option(t("选择目录的目标打印机"), ""));
        $("saved-printers").replaceChildren();
        $("binding-devices").replaceChildren();
        if (!devices.length)
            text('binding-devices', t("还没有保存的打印机\uFF0C点击\u201C管理设备\u201D搜索并添加\u3002"));
        devices.forEach((device) => {
            const label = `${device.model} · ${device.ip}`;
            const option = new Option(label, device.ip);
            option.disabled = device.supported === false;
            $("device-switch").append(option);
            if (device.supported !== false)
                $("monitor-target").append(new Option(label, device.ip));
            const row = document.createElement("div");
            row.className = "saved-printer";
            row.classList.toggle("selected", device.ip === state.ip && state.connection === "online");
            const statuses = { online: t("已连接"), discovered: t("本次搜索在线"), saved: t("已保存"), offline: t("未连接"), connecting: t("连接中"), reconnecting: t("重连中") };
            // nosec: XSS — device strings are escaped; actions are fixed DOM elements.
            row.innerHTML = `<div class="saved-printer-info"><strong>${esc(device.model)}</strong><small>${esc(device.ip)} · ${esc(statuses[device.connection] || t("已保存"))}</small></div><span class="rule-actions"></span>`;
            row.prepend(machineVisual(device));
            const actions = row.querySelector('.rule-actions');
            const connect = document.createElement('button');
            connect.type = 'button';
            connect.className = 'button small';
            connect.textContent = t("切换");
            connect.disabled = device.supported === false;
            connect.onclick = async () => { await switchDevice(device.ip); if (state.connection === 'online' && state.ip === device.ip)
                $("connection-dialog").close(); };
            const remove = document.createElement('button');
            remove.type = 'button';
            remove.className = 'text-button';
            remove.textContent = t("移除");
            remove.onclick = () => action('remove-device', remove, () => api('remove_printer', { ip: device.ip }));
            actions.append(connect, remove);
            $("saved-printers").append(row);
            const card = document.createElement('button');
            card.type = 'button';
            card.className = 'binding-device';
            card.dataset.targetIp = device.ip;
            card.disabled = device.supported === false || !device.board_id || !device.file_types?.length;
            const count = (state.monitor_rules || []).filter(r => r.target_ip === device.ip || r.members?.some(m => m.ip === device.ip)).length;
            const capability = card.disabled ? t("暂不可绑定 \u00B7 先连接确认格式") : device.file_types.join(' / ');
            // nosec: XSS — all saved device fields are escaped, icons are fixed.
            card.innerHTML = `<span class="binding-machine-copy"><strong>${esc(device.model)}</strong><span class="machine-ip">${esc(device.ip)}</span><small>${esc(capability)}</small><small>${count ? t("已绑定 {0} 个目录", count) : t("尚未绑定目录")}</small></span><span class="selection-check">${svg('check')}</span>`;
            card.prepend(machineVisual(device));
            card.onclick = () => {
                if (bindingMode === 'pool') {
                    if (poolTargets.has(device.ip))
                        poolTargets.delete(device.ip);
                    else
                        poolTargets.add(device.ip);
                    monitorDirty = true;
                    updateBindingSelection();
                    updateActions();
                }
                else {
                    $("monitor-target").value = device.ip;
                    $("monitor-target").dispatchEvent(new Event('change'));
                }
            };
            $("binding-devices").append(card);
        });
        $("device-switch").value = devices.some(d => d.ip === state.ip) ? state.ip : "";
        $("monitor-target").value = devices.some(d => d.ip === target) ? target : "";
        updateBindingSelection();
    }
    function updateBindingSelection() {
        const target = $("monitor-target").value;
        const device = (state.printers || []).find(p => p.ip === target);
        const pool = selectedPool(), pooled = bindingMode === 'pool';
        const first = pool[0];
        let formats = first?.file_types || [];
        pool.forEach(member => { formats = formats.filter(x => member.file_types.includes(x)); });
        const validPool = pool.length >= 2 && pool.length <= 16 && formats.length > 0
            && new Set(pool.map(p => p.board_id)).size === pool.length
            && pool.every(p => p.board_id && /^(V1\.|V3\.)/i.test(p.protocol) && modelKey(p.model) === modelKey(first.model));
        $('pool-help').hidden = !pooled;
        document.querySelectorAll('.binding-device').forEach(card => {
            const row = (state.printers || []).find(p => p.ip === card.dataset.targetIp);
            const selected = pooled ? poolTargets.has(card.dataset.targetIp) : card.dataset.targetIp === target;
            card.classList.toggle('selected', selected);
            card.setAttribute('aria-pressed', String(selected));
            const incompatible = pooled && (!/^(V1\.|V3\.)/i.test(row?.protocol) ||
                (!!first && (modelKey(first.model) !== modelKey(row?.model) ||
                    (!selected && pool.some(m => m.board_id === row?.board_id)))) || (!selected && pool.length >= 16));
            card.disabled = !row || row.supported === false || !row.board_id || !row.file_types?.length || incompatible;
            card.title = incompatible ? t("请选择相同型号\u3001不同主板且支持状态查询的设备") : '';
        });
        text('binding-destination-text', pooled ? (first
            ? t("{0} \u00B7 已选 {1} 台 \u00B7 每份切片仅分配一台{2}\uFF1A{3}", first.model, pool.length, formats.length ? ' · ' + formats.join(' / ') : t(" \u00B7 无共同格式"), pool.map(p => p.ip).join('、')) : t("选择至少两台同型号机器\uFF0C建立自动分配池")) : device
            ? t("这个目录的切片将发送至 {0} \u00B7 {1}", device.model, device.ip) : t("选择上方设备\uFF0C确定这个目录的接收目标"));
        $("binding-destination-text").parentElement.classList.toggle('selected', pooled ? validPool : !!device);
        $("save-monitor").disabled = !(pooled ? validPool : device?.board_id && device?.file_types?.length)
            || !$("watch-folder").value || working.has('monitor');
    }
    function editRule(rule = null) {
        editingRule = rule?.id || "";
        monitorDirty = true;
        $("watch-folder").value = rule?.folder || "";
        $("monitor-target").value = rule?.target_ip || "";
        bindingMode = rule?.mode === 'pool' ? 'pool' : 'single';
        poolTargets = new Set((rule?.members || []).map(m => m.ip));
        document.querySelector(`input[name="binding-mode"][value="${bindingMode}"]`).checked = true;
        $("monitor-enabled").checked = rule?.enabled ?? true;
        $("auto-enabled").checked = rule?.automatic ?? true;
        $("include-existing").checked = rule?.include_existing ?? false;
        text("rule-editor-title", rule ? t("编辑目录绑定") : t("添加目录绑定"));
        text('save-monitor', rule ? t("保存修改") : t("保存绑定"));
        updateBindingSelection();
        updateActions();
    }
    $("new-monitor").onclick = () => editRule();
    $("binding-manage").onclick = openConnection;
    document.querySelectorAll('input[name="binding-mode"]').forEach(input => {
        input.onchange = () => { bindingMode = input.value; monitorDirty = true; updateBindingSelection(); updateActions(); };
    });
    $("monitor-target").onchange = () => { monitorDirty = true; updateBindingSelection(); updateActions(); };
    function renderRules() {
        const rules = state.monitor_rules || [];
        const signature = JSON.stringify([rules, state.printers]);
        if (signature === rulesSignature)
            return;
        rulesSignature = signature;
        $("monitor-rules").replaceChildren();
        text('binding-count', rules.length);
        if (!rules.length) {
            const empty = document.createElement('div');
            empty.className = 'binding-empty';
            // nosec: XSS — fixed empty-state template.
            empty.innerHTML = t("{0}<div><strong>让切片找到自己的打印机</strong><p>选择固定设备或同型号机器池\uFF0C再绑定切片输出目录\u3002</p></div>", svg('folder'));
            $("monitor-rules").append(empty);
        }
        rules.forEach((rule) => {
            const device = (state.printers || []).find(p => p.ip === rule.target_ip);
            const row = document.createElement('div');
            row.className = 'monitor-rule';
            // nosec: XSS — device, IP and local folder text pass through esc().
            const folderName = rule.folder.split(/[\\/]/).filter(Boolean).pop() || rule.folder;
            const pooled = rule.mode === 'pool';
            const name = pooled ? t("{0} \u00B7 {1} 台机器池", device?.model || rule.members?.[0]?.model || t("同型号"), rule.members?.length || 0) : device?.model || rule.target_ip;
            const addresses = pooled ? rule.members.map(m => m.ip).join(' · ') : rule.target_ip;
            row.innerHTML = `<div class="rule-source">${svg('folder')}<div><strong>${esc(folderName)}</strong><small>${esc(rule.folder)}</small></div></div><span class="rule-arrow">${svg('arrow')}</span><div class="rule-destination"><div><strong>${esc(name)}</strong><small>${esc(addresses)}</small></div></div><span class="rule-state ${rule.enabled ? 'running' : ''}"><i class="dot"></i>${rule.enabled ? rule.automatic ? pooled ? t("自动分配中") : t("自动发送中") : t("仅发现文件") : t("已暂停")}</span><span class="rule-actions"></span>`;
            if (device)
                row.querySelector('.rule-destination').prepend(machineVisual(device));
            const actions = row.querySelector('.rule-actions');
            const toggle = document.createElement('button');
            toggle.className = 'button small';
            toggle.textContent = rule.enabled ? t("暂停") : t("启用");
            toggle.onclick = () => action('rule-toggle', toggle, () => api('monitor_rule_save', { ...rule, enabled: !rule.enabled }));
            const edit = document.createElement('button');
            edit.className = 'text-button';
            edit.textContent = t("编辑");
            edit.onclick = () => { editRule(rule); $("rule-editor-title").scrollIntoView({ block: 'start' }); };
            const remove = document.createElement('button');
            remove.className = 'text-button';
            remove.textContent = t("移除");
            remove.onclick = () => action('rule-remove', remove, async () => { await api('monitor_rule_remove', { id: rule.id }); if (editingRule === rule.id)
                editRule(); });
            actions.append(toggle, edit, remove);
            $("monitor-rules").append(row);
        });
    }
    [
        "connection-open",
        "top-connect",
        "empty-connect",
        "overview-connect",
    ].forEach((id) => ($(id).onclick = openConnection));
    $("connection-form").onsubmit = async (e) => {
        e.preventDefault();
        text("connection-error", "");
        await action("connect", $("connect-submit"), async () => {
            try {
                await api("connect", { ip: $("printer-ip").value.trim(), model_hint: $("connection-model").value });
                $("connection-dialog").close();
                notify(t("打印机已连接"));
            }
            catch (err) {
                text("connection-error", err.message);
            }
        });
    };
    function renderDiscovery(found) {
        const signature = JSON.stringify([found, state.discovery_state, state.discovery_error]);
        if (signature === discoverySignature)
            return;
        discoverySignature = signature;
        $('add-all-printers').disabled = !found.length || state.discovery_state === 'scanning';
        $('discovered-list').replaceChildren();
        if (!found.length) {
            text('discovered-list', state.discovery_state === 'scanning' ? t("正在搜索局域网\u2026") : state.discovery_error || t("未发现设备\uFF0C可手动输入 IP 地址\u3002"));
            return;
        }
        found.forEach((item) => {
            const b = document.createElement("button");
            b.type = "button";
            b.className = "discovered-printer";
            // nosec: XSS — fixed SVG/template; all external text fields use esc().
            b.innerHTML = `<span class="discovered-copy"><strong>${esc(item.model)}</strong><small>${esc(item.ip)} · ${esc(item.protocol || t("协议未报告"))}${item.supported === false ? t(" \u00B7 暂未适配") : ""}</small></span>${svg("arrow")}`;
            if (localModelImage(item.model_image))
                fleetImages.set(item.model, item.model_image);
            b.prepend(machineVisual(item));
            b.disabled = item.supported === false;
            b.onclick = () => {
                $("printer-ip").value = item.ip;
                $("connection-model").value = "";
                $("printer-ip").focus();
            };
            $("discovered-list").append(b);
        });
    }
    const scanNetwork = (button) => action('discover', button, async () => {
        text('overview-scan-status', t("正在扫描局域网\uFF0C请稍候\u2026"));
        text('discovered-list', t("正在搜索局域网\u2026"));
        const found = await api('discover');
        // Also supports isolated previews whose mock snapshot omits discovery state.
        state.discovered_printers = found;
        renderDiscovery(found);
    });
    $('discover').onclick = () => scanNetwork($('discover'));
    $('overview-scan').onclick = () => scanNetwork($('overview-scan'));
    $("add-all-printers").onclick = () => action("add-printers", $("add-all-printers"), async () => {
        const count = await api("add_printers");
        notify(t("已保存 {0} 台打印机", count));
    });
    $("disconnect").onclick = () => action("disconnect", $("disconnect"), async () => {
        await api("disconnect");
        $("connection-dialog").close();
        notify(t("已断开连接"));
    });
    $("terminal-open").onclick = () => action("terminal", $("terminal-open"), async () => {
        const cfg = await api("terminal_get");
        $("terminal-port").value = cfg.port;
        $("terminal-user").value = cfg.username;
        $("terminal-password").value = "";
        $("terminal-password").placeholder = cfg.has_password
            ? t("留空保留已保存的密码") : t("请输入维护密码");
        text("terminal-error", "");
        $("connection-dialog").close();
        $("terminal-dialog").showModal();
    });
    $("terminal-form").onsubmit = (e) => {
        e.preventDefault();
        const submit = e.submitter;
        action("terminal-save", submit, async () => {
            try {
                await api("terminal_save", {
                    port: Number($("terminal-port").value),
                    username: $("terminal-user").value.trim(),
                    password: $("terminal-password").value,
                });
                $("terminal-password").value = "";
                $("terminal-dialog").close();
                notify(t("读取设置已保存"));
            }
            catch (err) {
                text("terminal-error", err.message);
            }
        });
    };
    $("refresh-files").onclick = () => action("refresh", $("refresh-files"), async () => {
        imageCache.clear();
        fileSignature = "";
        await api("files");
    });
    function selectedFile() {
        return state.files.find((f) => f.id === selected);
    }
    function updateActions() {
        const f = selectedFile(), online = state.connection === "online", busy = !!state.busy || working.has("file") || working.has("control"), idle = !state.status_error && printerIdle();
        document.querySelectorAll('.overview-device').forEach(card => {
            card.disabled = card.dataset.unsupported === 'true' || busy || working.has('connect')
                || state.connection === 'connecting';
        });
        $('overview-scan').disabled = $('discover').disabled = state.discovery_state === 'scanning' || working.has('discover');
        $("refresh-files").disabled =
            !online || state.upload_only || state.files_state === "loading" || working.has("refresh");
        $("rename-file").disabled = !online || !f?.can_manage || busy || !idle;
        $("delete-file").disabled = !online || !f?.can_delete || busy || !idle;
        $("start-file").hidden = !f?.can_print;
        $("start-file").disabled = !online || !f?.can_print || busy || !idle || state.files_state !== "ready";
        text("print-note", f?.can_print
            ? idle ? t("确认所选切片后开始打印") : t("等待设备空闲后可开始打印")
            : f ? t("此文件请在打印机屏幕操作") : t("选择切片后查看可用操作"));
        $("terminal-open").disabled = !online || state.upload_only;
        const target = (state.printers || []).find(p => p.ip === $("monitor-target").value);
        const uploadOnlyTarget = bindingMode === 'pool' ? false : target ? /^(CHITU-UDP|EPAX-SMB)$/.test(target.protocol) : !!state.upload_only;
        $("auto-enabled").disabled = uploadOnlyTarget;
        if (uploadOnlyTarget)
            $("auto-enabled").checked = false;
        updateBindingSelection();
        $("device-switch").disabled = busy || state.connection === 'connecting' || working.has('connect');
        $("upload-files").disabled = !online || busy;
        $("upload-queue").disabled = !online || busy;
        $("disconnect").disabled = (!online && state.connection !== "reconnecting") || busy;
        const caps = state.capabilities || {};
        $("camera-toggle").disabled = !online || !caps.camera || (!cameraWanted && busy) || cameraOperations > 0;
        $("device-rename").disabled = !online || !caps.rename || busy || !idle;
        $("device-name").disabled = !online || !caps.rename;
        $("timelapse-toggle").disabled = !online || !caps.timelapse || busy || !idle;
        $("history-refresh").disabled = !online || !caps.history || state.history_state === 'loading';
        document
            .querySelectorAll("[data-control]")
            .forEach((b) => (b.disabled =
            !online ||
                state.upload_only ||
                busy ||
                !!state.status_error ||
                !state.printer_activity?.print_active));
    }
    async function toggleCamera(on = !cameraWanted) {
        const session = ++cameraSession;
        cameraOperations++;
        updateActions();
        cameraWanted = on;
        clearTimeout(cameraTimer);
        cameraRevision = -1;
        text('camera-toggle', on ? t("关闭摄像头") : t("打开摄像头"));
        $('camera-image').hidden = true;
        $('camera-image').removeAttribute('src');
        $('camera-placeholder').hidden = false;
        text('camera-message', on ? t("正在打开摄像头\u2026") : t("摄像头未开启"));
        text('camera-state', on ? t("连接中") : t("未开启"));
        text('camera-resolution', t("按需播放 \u00B7 节省资源"));
        try {
            await api(on ? 'camera_start' : 'camera_stop');
            if (on && (session !== cameraSession || !visible() || page !== 'device')) {
                await api('camera_stop');
                return;
            }
            if (on)
                pollCamera(session);
        }
        catch (e) {
            if (session === cameraSession) {
                cameraWanted = false;
                text('camera-message', e.message);
                text('camera-state', t("暂不可用"));
                text('camera-toggle', t("重新打开"));
            }
        }
        finally {
            cameraOperations--;
            updateActions();
        }
    }
    async function pollCamera(session) {
        if (!cameraWanted || session !== cameraSession || !visible() || page !== 'device')
            return;
        try {
            const result = await api('camera_frame', { revision: cameraRevision });
            if (session !== cameraSession)
                return;
            cameraRevision = result.revision;
            if (typeof result.frame === 'string' && result.frame.length < 1500000 && /^data:image\/jpeg;base64,[A-Za-z0-9+/=]+$/.test(result.frame)) {
                $('camera-image').src = result.frame;
                $('camera-image').hidden = false;
                $('camera-placeholder').hidden = true;
                text('camera-resolution', t("{0} \u00D7 {1} \u00B7 最高 4 帧/秒", result.width, result.height));
            }
            text('camera-state', result.state === 'streaming' ? t("实时画面") : t("连接中"));
            if (['error', 'stopped'].includes(result.state)) {
                cameraWanted = false;
                $('camera-image').hidden = true;
                $('camera-image').removeAttribute('src');
                $('camera-placeholder').hidden = false;
                text('camera-message', result.error || t("视频已停止\uFF0C点击重新打开"));
                text('camera-state', result.error ? t("暂不可用") : t("已停止"));
                text('camera-toggle', t("重新打开"));
                return;
            }
        }
        catch (e) {
            if (session !== cameraSession)
                return;
            await toggleCamera(false);
            text('camera-message', e.message);
            return;
        }
        if (cameraWanted && session === cameraSession)
            cameraTimer = setTimeout(() => pollCamera(session), 250);
    }
    $('camera-toggle').onclick = () => toggleCamera();
    $('device-rename').onclick = () => action('device-name', $('device-rename'), async () => {
        if (await api('device_control', { action: 'rename', value: $('device-name').value, confirmed: true }))
            notify(t("设备名称已更新"));
    });
    $('timelapse-toggle').onclick = () => action('timelapse', $('timelapse-toggle'), async () => {
        if (await api('device_control', { action: 'timelapse', value: state.status?.TimeLapseStatus !== 1, confirmed: true }))
            notify(t("延时摄影设置已更新"));
    });
    $('history-refresh').onclick = () => action('history', $('history-refresh'), () => api('history'));
    function renderDeviceTools() {
        const changed = deviceToolsIP !== state.ip;
        if (changed) {
            deviceToolsIP = state.ip;
            if (cameraWanted)
                toggleCamera(false);
        }
        if (changed || document.activeElement !== $('device-name'))
            $('device-name').value = state.device_name || state.model || '';
        if (state.connection !== 'online' && cameraWanted)
            toggleCamera(false);
        const caps = state.capabilities || {}, telemetry = state.telemetry || {};
        text('camera-description', caps.camera ? `${state.model} · ${state.ip}` : t("此设备未报告可用的摄像头"));
        if (!caps.camera && !cameraWanted)
            text('camera-message', t("当前设备没有可用摄像头"));
        text('timelapse-status', caps.timelapse ? state.status?.TimeLapseStatus === 1 ? t("已开启 \u00B7 打印时自动拍摄") : t("已关闭") : t("此设备暂不支持"));
        text('timelapse-toggle', state.status?.TimeLapseStatus === 1 ? t("关闭") : t("开启"));
        const readings = [];
        if (telemetry.uv_temperature !== undefined)
            readings.push([t("UV 温度"), Number(telemetry.uv_temperature).toFixed(1) + ' °C']);
        if (telemetry.tank_temperature !== undefined)
            readings.push([t("料槽温度"), Number(telemetry.tank_temperature).toFixed(1) + ' °C']);
        if (telemetry.tank_target !== undefined)
            readings.push([t("料槽目标"), Number(telemetry.tank_target).toFixed(0) + ' °C']);
        if (telemetry.heat_status !== undefined)
            readings.push([t("料槽加热"), telemetry.heat_status === 0 ? t("未加热") : telemetry.heat_status === 1 ? t("加热中") : t("状态 ") + telemetry.heat_status]);
        if (telemetry.release_film !== undefined)
            readings.push([t("离型膜使用"), Number(telemetry.release_film).toLocaleString() + t(" 次")]);
        if (telemetry.remaining_memory !== undefined)
            readings.push([t("剩余存储"), size(telemetry.remaining_memory)]);
        const signature = JSON.stringify(readings);
        if ($('device-telemetry').dataset.signature !== signature) {
            $('device-telemetry').dataset.signature = signature;
            $('device-telemetry').replaceChildren();
            readings.forEach(([label, value]) => {
                const row = document.createElement('div'), title = document.createElement('span'), number = document.createElement('strong');
                title.textContent = label;
                number.textContent = value;
                row.append(title, number);
                $('device-telemetry').append(row);
            });
        }
        const history = state.history || [], sig = JSON.stringify([state.ip, state.history_state, state.history_error, history]);
        if (historySignature === sig)
            return;
        historySignature = sig;
        text('history-count', history.length);
        $('device-history').replaceChildren();
        if (!history.length) {
            const empty = document.createElement('div');
            empty.className = 'blank-list';
            empty.textContent = state.history_error || (state.history_state === 'loading' ? t("正在读取历史记录\u2026") : state.history_state === 'ready' ? t("设备还没有打印历史") : t("点击\u201C读取最近记录\u201D查看最近 30 条打印历史\u3002"));
            $('device-history').append(empty);
            return;
        }
        history.forEach(item => {
            const row = document.createElement('div');
            row.className = 'history-row';
            const date = item.begin_time ? new Date(item.begin_time * 1000).toLocaleString(window.LayerDockI18n.language) : t("时间未提供");
            // nosec: XSS — history text fields are escaped, fixed layout only.
            row.innerHTML = t("<div><strong>{0}</strong><small>{1} \u00B7 {2} / {3} 层</small></div><span class=\"history-status\">{4}</span><span class=\"secondary\">延时摄影\uFF1A{5}</span>", esc(item.name || t("未命名任务")), esc(date), esc(item.layers ?? '—'), esc(item.total_layers ?? '—'), esc(item.status_label), esc(item.timelapse_label));
            $('device-history').append(row);
        });
    }
    function renderFiles() {
        let rows = [...state.files], q = $("file-search").value.trim().toLowerCase();
        if (q)
            rows = rows.filter((f) => f.name.toLowerCase().includes(q));
        rows.sort($("file-sort").value === "size"
            ? (a, b) => Number(b.size) - Number(a.size)
            : (a, b) => a.name.localeCompare(b.name, "zh-CN"));
        const body = $("file-rows");
        body.replaceChildren();
        rows.forEach((file) => {
            const row = document.createElement("tr");
            row.tabIndex = 0;
            row.classList.toggle("selected", file.id === selected);
            row.setAttribute("aria-selected", file.id === selected);
            row.dataset.id = file.id;
            // nosec: XSS — fixed SVG/template; all external text fields use esc().
            row.innerHTML = t("<td title=\"{0}\"><div class=\"file-cell\"><span class=\"file-symbol\">{1}</span><span class=\"file-copy\"><span class=\"file-name\">{2}</span><small>{3} 切片</small></span></div></td><td>{4}</td><td>{5}</td><td>{6}</td>", esc(file.name), svg("layers"), esc(file.name), esc(fileExtension(file.name).slice(1).toUpperCase()), file.size_pending && file.size == null ? t("读取中\u2026") : esc(size(file.size)), esc(file.source), svg("chevron"));
            row.onclick = () => select(file.id);
            row.onkeydown = (e) => {
                if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    select(file.id);
                }
            };
            body.append(row);
        });
        const empty = $("files-empty");
        empty.hidden = rows.length > 0;
        const heading = empty.querySelector("h3"), p = empty.querySelector("p");
        $("empty-connect").hidden = state.connection === "online";
        if (state.connection !== "online") {
            heading.textContent =
                state.connection === "reconnecting" ? t("正在恢复连接") : state.connection === "connecting" ? t("正在连接打印机") : t("连接你的打印机");
            p.textContent = state.connection === "reconnecting"
                ? t("等待打印机回连\uFF0C恢复后会自动读取文件\u3002") : t("连接后\uFF0C切片文件会显示在这里\u3002");
        }
        else if (state.files_state === "unsupported") {
            heading.textContent = t("通过旧协议发送切片");
            p.textContent = t("此通道支持手动上传\uFF1B文件列表和实时任务状态暂不可用\u3002请在打印机空闲时上传\u3002");
        }
        else if (state.files_state === "loading") {
            heading.textContent = t("正在读取文件");
            p.textContent = t("正在获取切片名称与文件信息\u2026");
        }
        else if (state.files_state === "error") {
            heading.textContent = t("文件读取失败");
            p.textContent = state.files_error || t("请刷新重试\uFF0C或检查文件读取设置\u3002");
        }
        else {
            heading.textContent = q ? t("没有匹配的切片") : t("这里还没有切片");
            p.textContent = q ? t("换一个关键词试试\u3002") : t("上传 {0} 切片开始使用\u3002", (state.file_types || [".goo"]).join(" / "));
        }
        text("file-visible", state.files_state === "loading"
            ? t("正在读取\u2026") : t("显示 {0} / {1} 个文件", rows.length, state.files.length));
    }
    function select(ident) {
        selected = ident;
        renderFiles();
        renderInspector(true);
        updateActions();
    }
    function renderInspector(force = false) {
        const f = selectedFile();
        text("selected-size", f ? (f.size_pending && f.size == null ? t("读取中\u2026") : size(f.size)) : "—");
        const signature = JSON.stringify([state.ip, state.files_revision, f?.id, f?.name, f?.source, f?.can_preview]);
        if (!force && signature === inspectorSignature)
            return;
        inspectorSignature = signature;
        const version = ++previewVersion;
        text("selected-format", fileExtension(f?.name).slice(1).toUpperCase() || "—");
        text("selected-extension", fileExtension(f?.name) || "—");
        $("preview-image").hidden = true;
        $("preview-placeholder").hidden = false;
        $("preview-placeholder").querySelector("p").textContent = f
            ? t("正在加载预览\u2026") : t("选择一个切片");
        text("selected-name", f?.name || t("尚未选择文件"));
        text("selected-source", f?.source || "—");
        text("preview-status", f ? t("正在读取文件内嵌图片\u2026") : t("在左侧选择切片\uFF0C查看预览与文件信息\u3002"));
        if (!f)
            return;
        if (!f.can_preview) {
            text("preview-status", f.size !== null && Number(f.size) === 0
                ? t("文件大小为 0 B\uFF0C没有可用预览\u3002") : t("当前文件没有可用预览\u3002"));
            $("preview-placeholder").querySelector("p").textContent = t("暂无预览");
            return;
        }
        if (imageCache.has(f.id)) {
            showImage(imageCache.get(f.id), version);
            return;
        }
        previewPending = { id: f.id, version };
        runPreview();
    }
    function showImage(image, version) {
        if (version !== previewVersion)
            return;
        $("preview-image").src = image;
        $("preview-image").hidden = false;
        $("preview-placeholder").hidden = true;
        text("preview-status", t("文件内嵌预览 \u00B7 290 \u00D7 290"));
    }
    async function previewOnCanvas(source) {
        const image = new Image();
        image.src = source;
        await image.decode();
        const width = image.naturalWidth, height = image.naturalHeight;
        if (!width || !height || width * height > 1024 * 1024)
            return source;
        const canvas = document.createElement("canvas");
        canvas.width = width;
        canvas.height = height;
        const context = canvas.getContext("2d");
        context.drawImage(image, 0, 0);
        const pixels = context.getImageData(0, 0, width, height);
        const rgba = pixels.data, queue = new Int32Array(width * height);
        let head = 0, tail = 0;
        const enqueue = (index) => {
            const offset = index * 4;
            if (rgba[offset] ||
                rgba[offset + 1] ||
                rgba[offset + 2] ||
                !rgba[offset + 3])
                return;
            rgba[offset + 3] = 0;
            queue[tail++] = index;
        };
        // GOO previews use a black backdrop. Remove only border-connected black;
        // enclosed dark details and all non-black model pixels keep their color.
        for (let x = 0; x < width; x++) {
            enqueue(x);
            enqueue((height - 1) * width + x);
        }
        for (let y = 0; y < height; y++) {
            enqueue(y * width);
            enqueue(y * width + width - 1);
        }
        while (head < tail) {
            const index = queue[head++], x = index % width;
            if (x > 0)
                enqueue(index - 1);
            if (x + 1 < width)
                enqueue(index + 1);
            if (index >= width)
                enqueue(index - width);
            if (index + width < width * height)
                enqueue(index + width);
        }
        context.putImageData(pixels, 0, 0);
        return canvas.toDataURL("image/png");
    }
    async function runPreview() {
        if (previewRunning)
            return;
        previewRunning = true;
        try {
            while (previewPending) {
                const request = previewPending;
                previewPending = null;
                try {
                    const source = await api("preview", { id: request.id });
                    if (request.version !== previewVersion)
                        continue;
                    const image = await previewOnCanvas(source).catch(() => source);
                    if (request.version === previewVersion) {
                        imageCache.set(request.id, image);
                        while (imageCache.size > 16)
                            imageCache.delete(imageCache.keys().next().value);
                        showImage(image, request.version);
                    }
                }
                catch (e) {
                    if (request.version === previewVersion) {
                        text("preview-status", e.message);
                        $("preview-placeholder").querySelector("p").textContent = t("预览暂不可用");
                    }
                }
            }
        }
        finally {
            previewRunning = false;
        }
    }
    $("file-search").oninput = renderFiles;
    $("file-sort").onchange = renderFiles;
    $("rename-file").onclick = () => {
        const f = selectedFile();
        if (!f)
            return;
        $("rename-input").value = f.name;
        text("rename-error", "");
        $("rename-dialog").dataset.fileId = f.id;
        $("rename-dialog").showModal();
        $("rename-input").focus();
        $("rename-input").setSelectionRange(0, Math.max(0, f.name.length - 4));
    };
    $("rename-form").onsubmit = (e) => {
        e.preventDefault();
        action("file", e.submitter, async () => {
            try {
                await api("rename", {
                    id: $("rename-dialog").dataset.fileId,
                    name: $("rename-input").value.trim(),
                    confirmed: true,
                });
                imageCache.clear();
                fileSignature = "";
                $("rename-dialog").close();
                notify(t("文件已重命名"));
            }
            catch (err) {
                text("rename-error", err.message);
            }
        });
    };
    $("delete-file").onclick = () => action("file", $("delete-file"), async () => {
        const f = selectedFile();
        if (!f)
            return;
        const done = await api("delete", { id: f.id, confirmed: true });
        if (done) {
            imageCache.clear();
            fileSignature = "";
            notify(t("文件已删除"));
        }
    });
    $("start-file").onclick = () => action("control", $("start-file"), async () => {
        if (await api("control", { action: "start", id: selected, confirmed: true }))
            notify(t("开始打印命令已发送"));
    });
    document.querySelectorAll("[data-control]").forEach((b) => (b.onclick = () => action("control", b, async () => {
        if (await api("control", { action: b.dataset.control, confirmed: true }))
            notify(t("控制命令已发送"));
    })));
    ["upload-files", "upload-queue"].forEach((id) => ($(id).onclick = () => action("upload", $(id), async () => {
        const count = await api("upload", { target_ip: state.ip });
        if (count) {
            notify(t("{0} 个切片已加入传输队列", count));
            route("automation");
        }
    })));
    $("choose-folder").onclick = () => action("folder", $("choose-folder"), async () => {
        const path = await api("choose_folder");
        if (path) {
            $("watch-folder").value = path;
            monitorDirty = true;
            updateBindingSelection();
        }
    });
    ["monitor-enabled", "auto-enabled", "include-existing"].forEach((id) => ($(id).onchange = () => (monitorDirty = true)));
    $("save-monitor").onclick = () => action("monitor", $("save-monitor"), async () => {
        editingRule = await api("monitor_rule_save", {
            id: editingRule,
            target_ip: $("monitor-target").value,
            mode: bindingMode,
            target_ips: [...poolTargets],
            folder: $("watch-folder").value,
            enabled: $("monitor-enabled").checked,
            automatic: $("auto-enabled").checked,
            include_existing: $("include-existing").checked,
        });
        monitorDirty = false;
        text("rule-editor-title", t("编辑目录绑定"));
        text('save-monitor', t("保存修改"));
        notify(bindingMode === 'pool' ? t("目录与机器池已绑定\uFF0C每份切片只分配一台") : t("目录与目标打印机已绑定"));
    });
    function activities(id, items) {
        const root = $(id);
        root.replaceChildren();
        if (!items.length) {
            // nosec: XSS — fixed SVG/template; all external text fields use esc().
            root.innerHTML = t("<div class=\"blank-list\">暂无活动\u3002连接打印机后\uFF0C操作记录会显示在这里\u3002</div>");
            return;
        }
        items.forEach((item) => {
            const e = document.createElement("div");
            e.className = `activity-item ${item.kind === "error" ? "error" : ""}`;
            // nosec: XSS — fixed SVG/template; all external text fields use esc().
            e.innerHTML = `<span>${svg(item.kind === "error" ? "info" : "check")}</span><span class="activity-message">${esc(item.message)}</span><span class="activity-time">${esc(item.time)}</span>`;
            root.append(e);
        });
    }
    function renderQueue() {
        const signature = JSON.stringify([state.queue, state.transfer]);
        if (signature === queueSignature)
            return;
        queueSignature = signature;
        const root = $("queue-list");
        root.replaceChildren();
        text("queue-count", state.queue.length);
        if (!state.queue.length) {
            // nosec: XSS — fixed SVG/template; all external text fields use esc().
            root.innerHTML = t("<div class=\"blank-list\">还没有传输任务\u3002上传切片\uFF0C或开启目录监视\u3002</div>");
            return;
        }
        [...state.queue].reverse().forEach((job) => {
            const e = document.createElement("div");
            e.className = "queue-item";
            // nosec: XSS — fixed SVG/template; all external text fields use esc().
            const pooled = job.mode === 'pool';
            const targetLabel = pooled && !job.target_ip ? t("{0} \u00B7 {1} 台机器池 \u00B7 等待分配", job.target_model, job.members?.length || 0) : job.target_model ? `${job.target_model} · ${job.target_ip}` : job.target_ip || "";
            e.innerHTML = `<span class="file-symbol">${svg("file")}</span><div class="queue-info"><div class="queue-name">${esc(job.name)}</div><small>${esc(targetLabel)} · ${job.automatic ? t("目录监视") : t("手动上传")}</small></div><span class="mono">${esc(size(job.size))}</span><span class="badge">${esc(job.label)}</span>`;
            if (job.state === "sending") {
                e.querySelector(".badge").textContent =
                    `${state.transfer.progress || 0}% · ${size(state.transfer.speed_bps)}/s`;
                e.querySelector(".queue-info small").textContent =
                    `${targetLabel} · ${state.transfer.label} · ${size(state.transfer.bytes_sent)} / ${size(job.size)}`;
            }
            if (job.state === "queued") {
                if (pooled) {
                    const select = document.createElement('select');
                    select.className = 'job-target';
                    select.setAttribute('aria-label', t("{0} 的目标设备", job.name));
                    select.append(new Option(t("自动分配空闲设备"), ''));
                    (job.members || []).forEach(m => select.append(new Option(`${m.ip} · ${m.board_id.slice(-8)}`, m.ip)));
                    select.value = job.pinned_target || '';
                    select.disabled = !!job.dispatching;
                    select.onchange = () => action(`assign-${job.id}`, select, () => api('assign_job', { id: job.id, target_ip: select.value }));
                    e.querySelector('.queue-info').append(select);
                }
                const b = document.createElement("button");
                b.className = "icon-button";
                b.title = t("取消任务");
                b.setAttribute("aria-label", t("取消任务"));
                b.disabled = !!job.dispatching;
                // nosec: XSS — fixed SVG/template; all external text fields use esc().
                b.innerHTML = svg("close");
                b.onclick = () => action(`cancel-${job.id}`, b, () => api("cancel_job", { id: job.id }));
                e.append(b);
            }
            if (job.state === 'uncertain') {
                const actions = document.createElement('div');
                actions.className = 'job-resolution';
                for (const [label, delivered] of [[t("已确认送达"), true], [t("结束任务"), false]]) {
                    const button = document.createElement('button');
                    button.className = 'button small';
                    button.textContent = label;
                    button.onclick = () => action(`resolve-${job.id}`, button, () => api('resolve_job', { id: job.id, delivered }));
                    actions.append(button);
                }
                e.querySelector('.queue-info').append(actions);
            }
            root.append(e);
        });
    }
    function displayModel(value) {
        return ["选择打印机", "已保存的打印机", "未知型号"].includes(value) ? t(value) : value;
    }
    function applyLanguage(value) {
        window.LayerDockI18n.setLanguage(value);
        fileSignature = activitySignature = queueSignature = fleetSignature = rulesSignature = "";
        overviewFleetSignature = discoverySignature = inspectorSignature = historySignature = "";
        if (!cameraWanted) {
            text('camera-toggle', t('打开摄像头'));
            text('camera-state', t('未开启'));
            text('camera-resolution', t('按需播放 · 节省资源'));
            text('camera-message', t(state.capabilities?.camera ? '摄像头未开启' : '当前设备没有可用摄像头'));
        }
        text('rule-editor-title', t(editingRule ? '编辑目录绑定' : '添加目录绑定'));
        text('save-monitor', t(editingRule ? '保存修改' : '保存绑定'));
        route(page);
    }
    function renderUpdate() {
        const update = state.update || {};
        const messages = {
            idle: t("尚未检查更新"), checking: t("正在检查 GitHub…"),
            current: t("已是最新正式版（{0}）", update.current || window.MARS_CONFIG.version),
            available: t("发现新版本 {0}，可前往发布页下载", update.latest || ""),
            error: ({rate_limit:t("GitHub 请求过于频繁，请稍后重试"),no_release:t("尚未发布正式版本"),
                     invalid:t("GitHub 返回的信息无效，请稍后重试")})[update.error] || t("无法连接 GitHub，请检查网络后重试")
        };
        text("app-version", "v" + window.MARS_CONFIG.version);
        text("update-status", messages[update.status] || messages.idle);
        text("update-checked", update.checked_at ? t("上次检查：{0}",update.checked_at) : "");
        $("check-update").disabled = update.status === "checking";
        $("app-settings-open").classList.toggle("has-update", update.status === "available");
        $("app-settings-open").title = update.status === "available" ? t("新版本") : t("软件设置");
        $("app-language").value = window.LayerDockI18n.language;
        $("check-on-startup").checked = state.check_updates !== false;
    }
    $("app-settings-open").onclick = () => { renderUpdate(); $("app-settings-dialog").showModal(); };
    $("app-language").onchange = () => action("language", $("app-language"), async () => {
        const language = $("app-language").value;
        await api("preferences", {language});
        // Keep the service and all printer operations alive. Only repaint the UI.
        applyLanguage(language);
        revision = -1;
    });
    $("check-on-startup").onchange = () => action("updates-pref", $("check-on-startup"),
        () => api("preferences", {check_updates:$("check-on-startup").checked}));
    $("check-update").onclick = () => action("updates", $("check-update"), async () => {
        state.update = await api("check_updates"); renderUpdate();
    });
    $("open-release").onclick = () => action("release", $("open-release"), () => api("open_release"));
    $("open-repository").onclick = () => action("repository", $("open-repository"), () => api("open_repository"));
    function render() {
        if (state.language && state.language !== window.LayerDockI18n.language) applyLanguage(state.language);
        renderUpdate();
        renderFleet();
        renderOverviewFleet();
        renderDiscovery(state.discovered_printers || []);
        renderRules();
        if (state.theme && state.theme !== theme)
            setTheme(state.theme);
        const online = state.connection === "online", connecting = ["connecting", "reconnecting"].includes(state.connection), statusText = online ? t("已连接") : state.connection === "reconnecting" ? t("正在恢复连接") : connecting ? t("连接中") : t("未连接");
        ["side-dot", "files-online-dot", "footer-dot"].forEach((id) => {
            $(id).classList.toggle("online", online);
            $(id).classList.toggle("connecting", connecting);
        });
        $("top-connection")
            .querySelector(".dot")
            .classList.toggle("online", online);
        $("top-connection").querySelector("span").textContent = statusText;
        text("side-status", online ? state.upload_only ? t("已连接 \u00B7 仅发送") : t("局域网连接正常") : statusText);
        text("side-model", displayModel(state.model));
        renderModelImage("side-model-image", "side-model-fallback");
        renderModelImage("overview-model-image", "overview-model-fallback");
        text("side-ip", state.ip || t("选择局域网设备"));
        // nosec: XSS — fixed SVG/template; all external text fields use esc().
        const connectLabel = svg(online ? "settings" : "link") + (online ? t("连接设置") : t("连接设备"));
        if ($("top-connect").innerHTML !== connectLabel)
            $("top-connect").innerHTML = connectLabel;
        text("files-device", online ? state.model : t("等待连接设备"));
        text("upload-target-label", online ? t("发送到 {0} \u00B7 {1}", state.model, state.ip) : t("先选择目标打印机\uFF0C再上传切片\u3002"));
        text("nav-file-count", online ? state.files.length : "—");
        text("file-total", t("{0} 个文件", state.files.length));
        const knownSizes = state.files.filter(f => f.size !== null && f.size !== undefined);
        text('file-bytes', state.file_sizes_state === 'loading' ? t("正在读取大小 \u00B7 {0}/{1}", state.file_sizes_completed || 0, state.file_sizes_total || 0) : !state.files.length ? '0 B' : !knownSizes.length ? t("大小未提供") :
            `${size(knownSizes.reduce((sum, f) => sum + (Number(f.size) || 0), 0))}${knownSizes.length < state.files.length ? t(" \u00B7 部分已读取") : ''}`);
        text("footer-status", state.busy === "upload"
            ? t("正在传输切片") : state.busy === "control"
            ? t("正在发送打印命令") : state.busy
            ? t("正在操作文件") : online
            ? t("设备已连接") : t("就绪"));
        text("footer-transfer", state.busy === "upload"
            ? `${state.transfer.label} · ${state.transfer.progress || 0}% · ${size(state.transfer.speed_bps)}/s`
            : t("层序 LayerDock \u00B7 本地运行"));
        $('overview-details').hidden = !['online', 'reconnecting'].includes(state.connection);
        text("overview-model", displayModel(state.model));
        text("overview-ip", online ? state.ip : t("尚未连接"));
        text("overview-firmware", state.firmware || "—");
        text("overview-protocol", state.protocol || "—");
        text("overview-state", online ? t("在线") : t("离线"));
        renderDeviceTools();
        $("overview-state").classList.toggle("online", online);
        const idle = printerIdle(), completed = state.printer_activity?.completed === true, job = state.status.PrintInfo || {};
        text("job-name", state.upload_only ? t("仅发送切片") : online
            ? job.Filename ||
                job.FileName ||
                (idle ? t("准备好下一次打印") : t("设备正在处理任务"))
            : t("等待设备连接"));
        text("job-detail", state.upload_only ? t("此协议尚无可靠的任务状态接口\uFF0C请在打印机上查看进度\u3002") : state.status_error ||
            (online
                ? idle
                    ? completed ? t("上一任务已完成\uFF0C可以传输和整理切片\u3002") : t("设备空闲\uFF0C可以传输和整理切片\u3002")
                    : t("打印进度由设备实时回报\u3002")
                : t("连接设备后查看任务进度\u3002")));
        const p = Math.min(100, Math.max(0, Number(job.Progress ?? job.PrintProgress ?? (job.TotalLayer > 0 ? job.CurrentLayer * 100 / job.TotalLayer : 0)) || 0));
        text("job-percent", online && !state.upload_only ? p.toFixed(p % 1 ? 1 : 0) : "—");
        $("job-progress").style.width = `${p}%`;
        text("job-layer", job.CurrentLayer ?? job.Layer ?? "—");
        text("job-state", state.upload_only ? t("未提供") : state.status_error
            ? t("等待更新") : online
            ? state.printer_activity?.label || t("状态未知")
            : t("离线"));
        const sig = JSON.stringify([
            state.connection,
            state.files_state,
            state.files_error,
            state.files_revision,
            state.files,
        ]);
        if (sig !== fileSignature) {
            fileSignature = sig;
            if (filesRevision !== state.files_revision) {
                filesRevision = state.files_revision;
                imageCache.clear();
            }
            for (const key of imageCache.keys())
                if (!state.files.some(f => f.id === key))
                    imageCache.delete(key);
            if (!state.files.some((f) => f.id === selected))
                selected = state.files[0]?.id || null;
            renderFiles();
            renderInspector();
        }
        const enabledRules = (state.monitor_rules || []).filter(r => r.enabled).length;
        text("monitor-badge", enabledRules ? t("{0} 条运行中", enabledRules) : t("未开启"));
        $("monitor-badge").classList.toggle("online", !!enabledRules);
        $("watch-dot").hidden = !enabledRules;
        const nextActivity = JSON.stringify(state.activity);
        if (activitySignature !== nextActivity) {
            activitySignature = nextActivity;
            activities("recent-activity", state.activity.slice(0, 4));
            activities("all-activity", state.activity);
        }
        renderQueue();
        updateActions();
    }
    async function poll() {
        if (polling || !window.pywebview?.api)
            return;
        polling = true;
        try {
            const next = await api("snapshot", { revision, model_image_revision: state.model_image_revision });
            if (next && next.revision !== revision) {
                // Stable images are omitted after acknowledgement; an empty/new image
                // on device changes is still applied by this merge.
                state = { ...state, ...next };
                revision = next.revision;
                if (visible())
                    render();
            }
        }
        catch (e) {
            text("footer-status", t("桌面连接暂不可用"));
        }
        finally {
            polling = false;
            clearTimeout(pollTimer);
            pollTimer = setTimeout(poll, !visible() ? 10000 : state.busy === "upload" ? 1000 : 2000);
        }
    }
    function boot() {
        if (booted)
            return;
        booted = true;
        poll();
    }
    if (window.pywebview?.api)
        boot();
    else
        window.addEventListener("pywebviewready", boot, { once: true });
    render();
})();
