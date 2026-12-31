/* Lokales Haushaltsbuch – Frontend (Zero external requests, XSS-safe DOM rendering) */

(function () {
  "use strict";

  const eurFmt = new Intl.NumberFormat("de-DE", {
    style: "currency",
    currency: "EUR",
  });

  function formatCents(cents) {
    return eurFmt.format((Number(cents) || 0) / 100);
  }

  function showToast(message, isError = false) {
    const toast = document.getElementById("toast");
    toast.textContent = message;
    toast.classList.toggle("error", isError);
    toast.classList.remove("hidden");
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => {
      toast.classList.add("hidden");
    }, 3500);
  }
  
  function getApiBase() {
    const p = window.location.pathname || "/";
    // Falls unter HA Ingress (/api/hassio_ingress/<token>/...), Prefix bis inkl. Token behalten
    const ingressMatch = p.match(/^(\/api\/hassio_ingress\/[^/]+)/);
    if (ingressMatch) {
        return ingressMatch[1];
    }
    // Lokaler / Standalone-Betrieb: Verzeichnis des aktuellen Pfads (ohne Dateiname)
    return p.endsWith("/") ? p.slice(0, -1) : p.replace(/\/[^/]*$/, "");
  }

  function resolveApiUrl(url) {
    if (/^https?:\/\//i.test(url)) return url;
    const clean = url.startsWith("/") ? url : `/${url}`;
    return `${getApiBase()}${clean}`;
  }
                         
  async function apiJson(url, options = {}) {
    const res = await fetch(resolveApiUrl(url), options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      let detail = data.detail;
      if (Array.isArray(detail)) {
        detail = detail
          .map((d) => {
            if (typeof d === "string") return d;
            const loc = Array.isArray(d.loc) ? d.loc.join(".") : "";
            return loc ? `${loc}: ${d.msg || JSON.stringify(d)}` : (d.msg || JSON.stringify(d));
          })
          .join("; ");
      } else if (detail && typeof detail === "object") {
        detail = detail.msg || JSON.stringify(detail);
      }
      throw new Error(detail || `HTTP ${res.status}`);
    }
    return data;
  }

  function parseEuroToCents(raw) {
    const str = String(raw || "").trim();
    if (!str) return null;
    let cleaned = str.replace(/\s+/g, "").replace(/€/g, "");
    if (cleaned.includes(",") && cleaned.includes(".")) {
      if (cleaned.lastIndexOf(",") > cleaned.lastIndexOf(".")) {
        cleaned = cleaned.replace(/\./g, "").replace(",", ".");
      } else {
        cleaned = cleaned.replace(/,/g, "");
      }
    } else if (cleaned.includes(",")) {
      cleaned = cleaned.replace(",", ".");
    }
    const num = Number(cleaned);
    if (!Number.isFinite(num)) return NaN;
    return Math.round(num * 100);
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  // --- Theme (Light / Dark) ---
  const THEME_STORAGE_KEY = "haushaltsbuch-theme";
  const themeToggleBtn = document.getElementById("btn-theme-toggle");

  function isDarkTheme() {
    return document.documentElement.getAttribute("data-theme") === "dark";
  }

  function applyTheme(theme) {
    const isDark = theme === "dark";
    document.documentElement.setAttribute("data-theme", isDark ? "dark" : "light");
    if (themeToggleBtn) {
      themeToggleBtn.textContent = isDark ? "☀️ Light" : "🌙 Dark";
    }
  }

  const savedTheme = localStorage.getItem(THEME_STORAGE_KEY);
  const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  applyTheme(savedTheme || (prefersDark ? "dark" : "light"));

  // --- Charts ---
  const FLOW_POSITIONS_STORAGE_KEY = "haushaltsbuch_account_flow_positions";
  let pieChart = null;
  let sankeyChart = null;
  let monthlyTrendChart = null;
  let balanceHistoryChart = null;
  let accountFlowChart = null;
  let lastPieItems = [];
  let lastSankeyData = { nodes: [], links: [] };
  let lastMonthlyTrend = [];
  let lastBalanceHistory = { months: [], total_cents: [], accounts: [] };
  let lastAccountFlowData = { accounts: [], nodes: [], edges: [], unpaired_transfers: [] };
  let currentGraphNodes = [];
  let accountFlowDragBound = false;

  function loadSavedFlowPositions() {
    try {
      const raw = localStorage.getItem(FLOW_POSITIONS_STORAGE_KEY);
      const parsed = raw ? JSON.parse(raw) : {};
      return parsed && typeof parsed === "object" ? parsed : {};
    } catch {
      return {};
    }
  }

  function saveFlowPositions(positions) {
    try {
      localStorage.setItem(FLOW_POSITIONS_STORAGE_KEY, JSON.stringify(positions));
    } catch {
      // ignore storage quota errors
    }
  }

  function bindAccountFlowDrag(chart) {
    if (!chart || accountFlowDragBound) return;
    accountFlowDragBound = true;

    let draggingNodeId = null;
    let dragStartPixel = null;
    let dragStartCoord = null;
    let didMove = false;
    const savedPositions = loadSavedFlowPositions();

    const getOffset = (zrEvt) => {
      if (zrEvt && typeof zrEvt.offsetX === "number" && typeof zrEvt.offsetY === "number") {
        return [zrEvt.offsetX, zrEvt.offsetY];
      }
      const nativeEvt = zrEvt && zrEvt.event ? zrEvt.event : null;
      if (nativeEvt && typeof nativeEvt.offsetX === "number" && typeof nativeEvt.offsetY === "number") {
        return [nativeEvt.offsetX, nativeEvt.offsetY];
      }
      return [0, 0];
    };

    // Panning bereits beim Hover über einem Node deaktivieren, damit RoamController keinen Drag abfängt
    chart.on("mouseover", (params) => {
      if (params.dataType === "node" && !draggingNodeId) {
        chart.setOption({ series: [{ roam: "scale" }] });
      }
    });

    chart.on("mouseout", (params) => {
      if (params.dataType === "node" && !draggingNodeId) {
        chart.setOption({ series: [{ roam: true }] });
      }
    });

    chart.on("mousedown", (params) => {
      if (params.dataType !== "node" || !params.name) return;
      const node = currentGraphNodes.find((n) => n.name === params.name);
      if (!node) return;
      draggingNodeId = params.name;
      dragStartPixel = getOffset(params.event);
      dragStartCoord = [node.x, node.y];
      didMove = false;
      chart.setOption({ series: [{ roam: false }] });
    });

    const zr = chart.getZr();
    zr.on("mousemove", (evt) => {
      if (!draggingNodeId || !dragStartPixel || !dragStartCoord) return;
      const node = currentGraphNodes.find((n) => n.name === draggingNodeId);
      if (!node) return;

      const curPixel = getOffset(evt);
      let dx = curPixel[0] - dragStartPixel[0];
      let dy = curPixel[1] - dragStartPixel[1];

      try {
        const p0 = chart.convertFromPixel({ seriesIndex: 0 }, dragStartPixel);
        const p1 = chart.convertFromPixel({ seriesIndex: 0 }, curPixel);
        if (
          Array.isArray(p0) &&
          Array.isArray(p1) &&
          Number.isFinite(p0[0]) &&
          Number.isFinite(p0[1]) &&
          Number.isFinite(p1[0]) &&
          Number.isFinite(p1[1])
        ) {
          dx = p1[0] - p0[0];
          dy = p1[1] - p0[1];
        }
      } catch {
        // fallback to raw pixel delta
      }

      if (Math.abs(dx) > 1 || Math.abs(dy) > 1) didMove = true;
      node.x = Math.round(dragStartCoord[0] + dx);
      node.y = Math.round(dragStartCoord[1] + dy);
      savedPositions[draggingNodeId] = { x: node.x, y: node.y };
      chart.setOption({ series: [{ data: currentGraphNodes }] });
    });

    const endDrag = () => {
      if (!draggingNodeId) return;
      if (didMove) {
        const merged = { ...loadSavedFlowPositions(), ...savedPositions };
        saveFlowPositions(merged);
      }
      draggingNodeId = null;
      dragStartPixel = null;
      dragStartCoord = null;
      chart.setOption({ series: [{ roam: true }] });
    };

    zr.on("mouseup", endDrag);
    zr.on("globalout", endDrag);
    window.addEventListener("mouseup", endDrag);

    chart.on("click", (params) => {
      if (params.dataType === "edge" && params.data) {
        openFlowEdgeModal(params.data);
      }
    });
  }

  function ensureCharts() {
    if (typeof echarts === "undefined") return;
    if (!pieChart) {
      pieChart = echarts.init(document.getElementById("chart-pie"));
      pieChart.on("click", (params) => {
        if (!params || params.dataType === "edge") return;
        const d = params.data || {};
        const matched = (lastPieItems || []).find((item) => item.name === params.name);
        const txs = Array.isArray(d.transactions)
          ? d.transactions
          : matched && Array.isArray(matched.transactions)
            ? matched.transactions
            : [];
        const valCents = Number.isFinite(d.value_cents)
          ? d.value_cents
          : matched
            ? matched.value_cents
            : Math.round((Number(params.value) || 0) * 100);
        openFlowEdgeModal({
          title: `Ausgaben · ${params.name}`,
          subtitle: `Summe: ${formatCents(valCents)} · Ausgabe · ${txs.length} Buchung(en)`,
          value: valCents,
          kind: "expense",
          transactions: txs,
        });
      });
    }
    if (!sankeyChart) {
      sankeyChart = echarts.init(document.getElementById("chart-sankey"));
      sankeyChart.on("click", (params) => {
        if (!params) return;
        const nodes = (lastSankeyData && lastSankeyData.nodes) || [];
        const links = (lastSankeyData && lastSankeyData.links) || [];
        const displayMap = {};
        nodes.forEach((n) => {
          displayMap[n.name] = n.display_name || n.name;
        });

        if (params.dataType === "edge" && params.data) {
          const d = params.data;
          const matched = links.find((l) => l.source === d.source && l.target === d.target);
          const txs = Array.isArray(d.transactions)
            ? d.transactions
            : matched && Array.isArray(matched.transactions)
              ? matched.transactions
              : [];
          const valCents = Number.isFinite(d.value_cents)
            ? d.value_cents
            : matched
              ? matched.value_cents
              : Math.round((Number(d.value) || 0) * 100);
          const src = displayMap[d.source] || d.source;
          const tgt = displayMap[d.target] || d.target;
          openFlowEdgeModal({
            title: `${src} → ${tgt}`,
            subtitle: `Summe: ${formatCents(valCents)} · ${txs.length} Buchung(en)`,
            value: valCents,
            transactions: txs,
          });
        } else if (params.dataType === "node") {
          const nodeId = params.name || (params.data && params.data.name);
          const matched = nodes.find((n) => n.name === nodeId);
          const txs =
            params.data && Array.isArray(params.data.transactions)
              ? params.data.transactions
              : matched && Array.isArray(matched.transactions)
                ? matched.transactions
                : [];
          const valCents = Math.round((Number(params.value) || 0) * 100);
          const label = displayMap[nodeId] || nodeId;
          openFlowEdgeModal({
            title: label,
            subtitle: `Summe: ${formatCents(valCents)} · ${txs.length} Buchung(en)`,
            value: valCents,
            transactions: txs,
          });
        }
      });
    }
    if (!monthlyTrendChart) {
      const trendDom = document.getElementById("chart-monthly-trend");
      if (trendDom) {
        monthlyTrendChart = echarts.init(trendDom);
        monthlyTrendChart.on("click", (params) => {
          if (params && params.name && /^\d{4}-\d{2}$/.test(params.name)) {
            applyMonthFilter(params.name, "analytics");
          }
        });
      }
    }
    if (!balanceHistoryChart) {
      const balDom = document.getElementById("chart-balance-history");
      if (balDom) {
        balanceHistoryChart = echarts.init(balDom);
      }
    }
    if (!accountFlowChart) {
      const flowDom = document.getElementById("chart-account-flow");
      if (flowDom) {
        accountFlowChart = echarts.init(flowDom);
        bindAccountFlowDrag(accountFlowChart);
      }
    }
  }

  function resizeCharts() {
    if (pieChart) pieChart.resize();
    if (sankeyChart) sankeyChart.resize();
    if (monthlyTrendChart) monthlyTrendChart.resize();
    if (balanceHistoryChart) balanceHistoryChart.resize();
    if (accountFlowChart) accountFlowChart.resize();
  }

  window.addEventListener("resize", resizeCharts);

  if (themeToggleBtn) {
    themeToggleBtn.addEventListener("click", () => {
      const next = isDarkTheme() ? "light" : "dark";
      localStorage.setItem(THEME_STORAGE_KEY, next);
      applyTheme(next);
      renderPieChart(lastPieItems);
      renderSankeyChart(lastSankeyData);
      renderMonthlyTrendChart(lastMonthlyTrend);
      renderBalanceHistoryChart(lastBalanceHistory);
      renderAccountFlowChart(lastAccountFlowData);
    });
  }

  // --- Tab Navigation ---
  const tabButtons = document.querySelectorAll(".tab-btn");
  const tabPanels = document.querySelectorAll(".tab-panel");

  function switchTab(tabName) {
    tabButtons.forEach((btn) => {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    tabPanels.forEach((panel) => {
      panel.classList.toggle("active", panel.id === `tab-${tabName}`);
    });
    if (tabName === "dashboard") {
      loadAnalytics();
      setTimeout(resizeCharts, 50);
    } else if (tabName === "accounts") {
      loadAccountFlow();
      setTimeout(resizeCharts, 50);
    } else if (tabName === "import") {
      loadUncategorized();
    } else if (tabName === "rules") {
      loadRules();
    } else if (tabName === "transactions") {
      loadAllTransactions();
    }
  }

  tabButtons.forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  // --- Shared Metadata (Categories & Profiles) ---
  async function loadCategories() {
    try {
      const data = await apiJson("/api/categories");
      const dl = document.getElementById("categories-datalist");
      dl.replaceChildren();
      (data.categories || []).forEach((cat) => {
        const opt = document.createElement("option");
        opt.value = cat;
        dl.appendChild(opt);
      });
    } catch (err) {
      showToast(`Kategorien konnten nicht geladen werden: ${err.message}`, true);
    }
  }

  async function loadProfiles() {
    try {
      const data = await apiJson("/api/profiles");
      const sel = document.getElementById("profile-name");
      sel.replaceChildren();
      const profiles = data.profiles || [];
      if (profiles.length === 0) {
        const opt = el("option", null, "default_de");
        opt.value = "default_de";
        sel.appendChild(opt);
      } else {
        profiles.forEach((p) => {
          const opt = el("option", null, `${p.name} – ${p.description}`);
          opt.value = p.name;
          sel.appendChild(opt);
        });
      }
    } catch (err) {
      showToast(`Profile konnten nicht geladen werden: ${err.message}`, true);
    }
  }

  // --- Tab 1: Dashboard & Analytics ---
  async function loadAnalytics() {
    const fromVal = document.getElementById("filter-from").value;
    const toVal = document.getElementById("filter-to").value;
    const params = new URLSearchParams();
    if (fromVal) params.set("from", fromVal);
    if (toVal) params.set("to", toVal);

    try {
      const qs = params.toString();
      const data = await apiJson(`/api/analytics${qs ? `?${qs}` : ""}`);
      const kpis = data.kpis || {};

      document.getElementById("kpi-income").textContent = formatCents(kpis.income_cents);
      document.getElementById("kpi-expense").textContent = formatCents(kpis.expense_cents);
      const totalSavedEl = document.getElementById("kpi-total-saved");
      if (totalSavedEl) {
        totalSavedEl.textContent = formatCents(kpis.total_saved_cents);
      }
      const balEl = document.getElementById("kpi-balance");
      balEl.textContent = formatCents(kpis.balance_cents);
      balEl.classList.toggle("text-income", (kpis.balance_cents || 0) > 0);
      balEl.classList.toggle("text-expense", (kpis.balance_cents || 0) < 0);

      const uncatCount = kpis.uncategorized_count || 0;
      document.getElementById("kpi-uncategorized").textContent = String(uncatCount);
      updateUncatBadge(uncatCount);

      renderPieChart(data.pie_expenses || []);
      renderSankeyChart(data.sankey || { nodes: [], links: [] });
      renderMonthlyTrendChart(data.monthly_trend || []);
      renderBalanceHistoryChart(data.balance_history || { months: [], total_cents: [], accounts: [] });
    } catch (err) {
      showToast(`Analytics-Fehler: ${err.message}`, true);
    }
  }

  function updateUncatBadge(count) {
    const badge = document.getElementById("uncategorized-badge");
    badge.textContent = String(count);
    badge.classList.toggle("hidden", count <= 0);
  }

  function renderPieChart(items) {
    lastPieItems = items || [];
    ensureCharts();
    const chartDom = document.getElementById("chart-pie");
    const emptyDom = document.getElementById("chart-pie-empty");

    if (!items || items.length === 0) {
      chartDom.classList.add("hidden");
      emptyDom.classList.remove("hidden");
      if (pieChart) pieChart.clear();
      return;
    }

    chartDom.classList.remove("hidden");
    emptyDom.classList.add("hidden");
    if (!pieChart) return;

    const dark = isDarkTheme();
    const textColor = dark ? "#e2e8f0" : "#1e293b";
    const borderColor = dark ? "#1e293b" : "#ffffff";

    pieChart.setOption({
      tooltip: {
        trigger: "item",
        backgroundColor: dark ? "#0f172a" : "#ffffff",
        borderColor: dark ? "#334155" : "#dfe4ea",
        textStyle: { color: textColor },
        formatter: (p) => `${p.name}: ${eurFmt.format(p.value)} (${p.percent}%)`,
      },
      legend: {
        type: "scroll",
        bottom: 0,
        textStyle: { color: textColor },
        pageTextStyle: { color: textColor },
      },
      series: [
        {
          name: "Ausgaben",
          type: "pie",
          radius: ["42%", "70%"],
          center: ["50%", "45%"],
          itemStyle: { borderRadius: 6, borderColor, borderWidth: 2 },
          label: { show: false },
          data: items.map((d) => ({
            name: d.name,
            value: Number((d.value_cents / 100).toFixed(2)),
            value_cents: d.value_cents,
            transactions: d.transactions || [],
          })),
        },
      ],
    }, true);
    pieChart.resize();
  }

  function renderSankeyChart(sankey) {
    lastSankeyData = sankey || { nodes: [], links: [] };
    ensureCharts();
    const chartDom = document.getElementById("chart-sankey");
    const emptyDom = document.getElementById("chart-sankey-empty");

    const nodes = lastSankeyData.nodes || [];
    const links = lastSankeyData.links || [];

    if (nodes.length === 0 || links.length === 0) {
      chartDom.classList.add("hidden");
      emptyDom.classList.remove("hidden");
      if (sankeyChart) sankeyChart.clear();
      return;
    }

    chartDom.classList.remove("hidden");
    emptyDom.classList.add("hidden");
    if (!sankeyChart) return;

    const dark = isDarkTheme();
    const textColor = dark ? "#e2e8f0" : "#1e293b";

    const displayMap = {};
    nodes.forEach((n) => {
      displayMap[n.name] = n.display_name || n.name;
    });

    sankeyChart.setOption({
      tooltip: {
        trigger: "item",
        triggerOn: "mousemove",
        backgroundColor: dark ? "#0f172a" : "#ffffff",
        borderColor: dark ? "#334155" : "#dfe4ea",
        textStyle: { color: textColor },
        formatter: (params) => {
          if (params.dataType === "edge") {
            const src = displayMap[params.data.source] || params.data.source;
            const tgt = displayMap[params.data.target] || params.data.target;
            return `${src} → ${tgt}: ${eurFmt.format(params.data.value)}`;
          }
          const label = displayMap[params.name] || params.name;
          return `${label}: ${eurFmt.format(params.value)}`;
        },
      },
      series: [
        {
          type: "sankey",
          emphasis: { focus: "adjacency" },
          nodeAlign: "left",
          layoutIterations: 32,
          data: nodes.map((n) => ({
            name: n.name,
            transactions: n.transactions || [],
          })),
          links: links.map((l) => ({
            source: l.source,
            target: l.target,
            value: Number((l.value_cents / 100).toFixed(2)),
            value_cents: l.value_cents,
            transactions: l.transactions || [],
          })),
          label: {
            color: textColor,
            formatter: (params) => displayMap[params.name] || params.name,
            fontSize: 12,
          },
          lineStyle: {
            color: "gradient",
            curveness: 0.5,
          },
        },
      ],
    }, true);
    sankeyChart.resize();
  }

  function renderMonthlyTrendChart(items) {
    lastMonthlyTrend = items || [];
    ensureCharts();
    const chartDom = document.getElementById("chart-monthly-trend");
    const emptyDom = document.getElementById("chart-monthly-trend-empty");
    if (!chartDom || !emptyDom) return;

    if (!lastMonthlyTrend.length) {
      chartDom.classList.add("hidden");
      emptyDom.classList.remove("hidden");
      if (monthlyTrendChart) monthlyTrendChart.clear();
      return;
    }

    chartDom.classList.remove("hidden");
    emptyDom.classList.add("hidden");
    if (!monthlyTrendChart) return;

    const dark = isDarkTheme();
    const textColor = dark ? "#e2e8f0" : "#1e293b";
    const splitLineCol = dark ? "rgba(148, 163, 184, 0.16)" : "rgba(15, 23, 42, 0.08)";

    const months = lastMonthlyTrend.map((d) => d.month);
    const toEur = (cents) => Number(((cents || 0) / 100).toFixed(2));

    monthlyTrendChart.setOption(
      {
        tooltip: {
          trigger: "axis",
          axisPointer: { type: "shadow" },
          backgroundColor: dark ? "#0f172a" : "#ffffff",
          borderColor: dark ? "#334155" : "#dfe4ea",
          textStyle: { color: textColor },
          valueFormatter: (val) => eurFmt.format(val),
        },
        legend: {
          bottom: 0,
          textStyle: { color: textColor },
        },
        grid: { left: 56, right: 16, top: 24, bottom: 44 },
        xAxis: {
          type: "category",
          data: months,
          axisLabel: { color: textColor },
        },
        yAxis: {
          type: "value",
          axisLabel: {
            color: textColor,
            formatter: (v) => `${v} €`,
          },
          splitLine: { lineStyle: { color: splitLineCol } },
        },
        series: [
          {
            name: "Einnahmen",
            type: "bar",
            data: lastMonthlyTrend.map((d) => toEur(d.income_cents)),
            itemStyle: { color: dark ? "#4ade80" : "#16a34a", borderRadius: [4, 4, 0, 0] },
          },
          {
            name: "Ausgaben",
            type: "bar",
            data: lastMonthlyTrend.map((d) => toEur(d.expense_cents)),
            itemStyle: { color: dark ? "#f87171" : "#dc2626", borderRadius: [4, 4, 0, 0] },
          },
          {
            name: "Sparen",
            type: "bar",
            data: lastMonthlyTrend.map((d) => toEur(d.savings_cents)),
            itemStyle: { color: dark ? "#38bdf8" : "#0284c7", borderRadius: [4, 4, 0, 0] },
          },
          {
            name: "Saldo",
            type: "line",
            smooth: true,
            symbolSize: 7,
            data: lastMonthlyTrend.map((d) => toEur(d.balance_cents)),
            lineStyle: { width: 2.5, color: dark ? "#fbbf24" : "#d97706" },
            itemStyle: { color: dark ? "#fbbf24" : "#d97706" },
          },
        ],
      },
      true
    );
    monthlyTrendChart.resize();
  }

  function renderBalanceHistoryChart(history) {
    lastBalanceHistory = history || { months: [], total_cents: [], accounts: [] };
    ensureCharts();
    const chartDom = document.getElementById("chart-balance-history");
    const emptyDom = document.getElementById("chart-balance-history-empty");
    if (!chartDom || !emptyDom) return;

    const months = lastBalanceHistory.months || [];
    const accounts = lastBalanceHistory.accounts || [];
    const totalCents = lastBalanceHistory.total_cents || [];

    if (!months.length || !accounts.length) {
      chartDom.classList.add("hidden");
      emptyDom.classList.remove("hidden");
      if (balanceHistoryChart) balanceHistoryChart.clear();
      return;
    }

    chartDom.classList.remove("hidden");
    emptyDom.classList.add("hidden");
    if (!balanceHistoryChart) return;

    const dark = isDarkTheme();
    const textColor = dark ? "#e2e8f0" : "#1e293b";
    const splitLineCol = dark ? "rgba(148, 163, 184, 0.16)" : "rgba(15, 23, 42, 0.08)";
    const toEur = (cents) => Number(((cents || 0) / 100).toFixed(2));
    const palette = ["#38bdf8", "#4ade80", "#f472b6", "#fbbf24", "#a78bfa", "#fb923c"];

    const series = [
      {
        name: "Gesamtvermögen",
        type: "line",
        smooth: true,
        symbolSize: 7,
        data: totalCents.map(toEur),
        lineStyle: { width: 3, color: dark ? "#60a5fa" : "#2563eb" },
        itemStyle: { color: dark ? "#60a5fa" : "#2563eb" },
        areaStyle: {
          color: dark ? "rgba(96, 165, 250, 0.14)" : "rgba(37, 99, 235, 0.10)",
        },
      },
      ...accounts.map((acc, idx) => {
        const col = palette[idx % palette.length];
        return {
          name: acc.account_name,
          type: "line",
          smooth: true,
          symbolSize: 5,
          data: (acc.balances_cents || []).map(toEur),
          lineStyle: { width: 1.8, type: "dashed", color: col },
          itemStyle: { color: col },
        };
      }),
    ];

    balanceHistoryChart.setOption(
      {
        tooltip: {
          trigger: "axis",
          backgroundColor: dark ? "#0f172a" : "#ffffff",
          borderColor: dark ? "#334155" : "#dfe4ea",
          textStyle: { color: textColor },
          valueFormatter: (val) => eurFmt.format(val),
        },
        legend: {
          type: "scroll",
          bottom: 0,
          textStyle: { color: textColor },
          pageTextStyle: { color: textColor },
        },
        grid: { left: 62, right: 16, top: 24, bottom: 44 },
        xAxis: {
          type: "category",
          data: months,
          axisLabel: { color: textColor },
        },
        yAxis: {
          type: "value",
          axisLabel: {
            color: textColor,
            formatter: (v) => `${v} €`,
          },
          splitLine: { lineStyle: { color: splitLineCol } },
        },
        series,
      },
      true
    );
    balanceHistoryChart.resize();
  }

  function syncPeriodInputs(ym, fromVal, toVal) {
    ["filter-month", "flow-filter-month"].forEach((id) => {
      const elNode = document.getElementById(id);
      if (elNode) elNode.value = ym;
    });
    ["filter-from", "flow-filter-from"].forEach((id) => {
      const elNode = document.getElementById(id);
      if (elNode) elNode.value = fromVal;
    });
    ["filter-to", "flow-filter-to"].forEach((id) => {
      const elNode = document.getElementById(id);
      if (elNode) elNode.value = toVal;
    });
  }

  function applyMonthFilter(ym, target = "analytics") {
    if (!ym || !/^\d{4}-\d{2}$/.test(ym)) {
      syncPeriodInputs("", "", "");
      if (target === "flow") loadAccountFlow();
      else loadAnalytics();
      return;
    }
    const [yearStr, monthStr] = ym.split("-");
    const year = Number(yearStr);
    const month = Number(monthStr);
    const lastDay = new Date(year, month, 0).getDate();
    syncPeriodInputs(ym, `${ym}-01`, `${ym}-${String(lastDay).padStart(2, "0")}`);
    if (target === "flow") loadAccountFlow();
    else loadAnalytics();
  }

  function shiftMonthFilter(delta, target = "analytics") {
    const monthEl = document.getElementById("filter-month");
    let year;
    let month;
    if (monthEl.value && /^\d{4}-\d{2}$/.test(monthEl.value)) {
      const [y, m] = monthEl.value.split("-").map(Number);
      year = y;
      month = m - 1 + delta;
    } else {
      const base = document.getElementById("filter-from").value;
      const d = base ? new Date(`${base}T00:00:00`) : new Date();
      year = d.getFullYear();
      month = d.getMonth() + (base ? delta : 0);
    }
    const targetDate = new Date(year, month, 1);
    const ym = `${targetDate.getFullYear()}-${String(targetDate.getMonth() + 1).padStart(2, "0")}`;
    applyMonthFilter(ym, target);
  }

  document.getElementById("filter-month").addEventListener("change", (e) => {
    applyMonthFilter(e.target.value, "analytics");
  });
  document.getElementById("btn-prev-month").addEventListener("click", () => shiftMonthFilter(-1, "analytics"));
  document.getElementById("btn-next-month").addEventListener("click", () => shiftMonthFilter(1, "analytics"));
  ["filter-from", "filter-to"].forEach((id) => {
    document.getElementById(id).addEventListener("input", () => {
      syncPeriodInputs(
        "",
        document.getElementById("filter-from").value,
        document.getElementById("filter-to").value
      );
    });
  });

  document.getElementById("btn-apply-analytics").addEventListener("click", loadAnalytics);
  document.getElementById("btn-reset-analytics").addEventListener("click", () => {
    syncPeriodInputs("", "", "");
    loadAnalytics();
  });

  // Synchronisierte Zeitraum-Controls im Tab Kontenfluss
  const flowMonthEl = document.getElementById("flow-filter-month");
  if (flowMonthEl) {
    flowMonthEl.addEventListener("change", (e) => applyMonthFilter(e.target.value, "flow"));
  }
  const flowPrevBtn = document.getElementById("btn-flow-prev-month");
  if (flowPrevBtn) {
    flowPrevBtn.addEventListener("click", () => shiftMonthFilter(-1, "flow"));
  }
  const flowNextBtn = document.getElementById("btn-flow-next-month");
  if (flowNextBtn) {
    flowNextBtn.addEventListener("click", () => shiftMonthFilter(1, "flow"));
  }
  ["flow-filter-from", "flow-filter-to"].forEach((id) => {
    const inputEl = document.getElementById(id);
    if (inputEl) {
      inputEl.addEventListener("input", () => {
        syncPeriodInputs(
          "",
          document.getElementById("flow-filter-from").value,
          document.getElementById("flow-filter-to").value
        );
      });
    }
  });
  const applyFlowBtn = document.getElementById("btn-apply-flow");
  if (applyFlowBtn) {
    applyFlowBtn.addEventListener("click", loadAccountFlow);
  }
  const resetFlowBtn = document.getElementById("btn-reset-flow");
  if (resetFlowBtn) {
    resetFlowBtn.addEventListener("click", () => {
      syncPeriodInputs("", "", "");
      loadAccountFlow();
    });
  }

  // --- Tab 2: Kontenfluss (PV-Schema) ---
  async function loadAccountFlow() {
    const fromVal = document.getElementById("filter-from").value;
    const toVal = document.getElementById("filter-to").value;
    const params = new URLSearchParams();
    if (fromVal) params.set("from", fromVal);
    if (toVal) params.set("to", toVal);

    const periodEl = document.getElementById("account-flow-period");
    if (periodEl) {
      if (fromVal || toVal) {
        periodEl.textContent = `Zeitraum: ${fromVal || "Anfang"} bis ${toVal || "Heute"} · Klick auf eine Verbindung zeigt Buchungen`;
      } else {
        periodEl.textContent = "Zeitraum: Alle Buchungen · Klick auf eine Verbindung zeigt Buchungen";
      }
    }

    try {
      const qs = params.toString();
      const data = await apiJson(`/api/accounts/flow${qs ? `?${qs}` : ""}`);
      lastAccountFlowData = data;
      renderAccountFlowChart(data);
      renderAccountCards(data.accounts || []);
      renderUnpairedTransfers(data.unpaired_transfers || []);
    } catch (err) {
      showToast(`Kontenfluss-Fehler: ${err.message}`, true);
    }
  }

  function renderAccountFlowChart(flowData) {
    lastAccountFlowData = flowData || { accounts: [], nodes: [], edges: [], unpaired_transfers: [] };
    ensureCharts();
    const chartDom = document.getElementById("chart-account-flow");
    const emptyDom = document.getElementById("chart-account-flow-empty");
    if (!chartDom || !emptyDom) return;

    const nodes = lastAccountFlowData.nodes || [];
    const edges = lastAccountFlowData.edges || [];

    if (nodes.length === 0 || edges.length === 0) {
      chartDom.classList.add("hidden");
      emptyDom.classList.remove("hidden");
      if (accountFlowChart) accountFlowChart.clear();
      return;
    }

    chartDom.classList.remove("hidden");
    emptyDom.classList.add("hidden");
    if (!accountFlowChart) return;

    const dark = isDarkTheme();
    const textColor = dark ? "#e2e8f0" : "#1e293b";
    const cardBg = dark ? "#1e293b" : "#ffffff";
    const borderCol = dark ? "#475569" : "#cbd5e1";

    const kindColors = {
      income: dark ? "#4ade80" : "#16a34a",
      expense: dark ? "#f87171" : "#dc2626",
      savings: dark ? "#38bdf8" : "#0284c7",
      transfer: dark ? "#94a3b8" : "#64748b",
    };

    // PV-Schema Layout-Koordinaten berechnen (überlappungsfrei)
    const coords = {};
    const accountNodes = nodes.filter((n) => n.node_type === "account");
    const rightExternalNodes = nodes.filter(
      (n) => n.node_type === "external" && n.id !== "ext:income"
    );

    const primaryAccount =
      accountNodes.find((n) => n.label.toLowerCase() === "girokonto") || accountNodes[0];
    const secondaryAccounts = primaryAccount
      ? accountNodes.filter((n) => n.id !== primaryAccount.id)
      : [];

    const rowSpacing = 125;
    const maxRows = Math.max(1, secondaryAccounts.length, rightExternalNodes.length);
    const canvasHeight = Math.max(480, maxRows * rowSpacing + 90);
    chartDom.style.height = `${canvasHeight}px`;
    const centerY = Math.round(canvasHeight / 2);

    if (nodes.some((n) => n.id === "ext:income")) {
      coords["ext:income"] = { x: 80, y: centerY };
    }

    if (primaryAccount) {
      coords[primaryAccount.id] = { x: 340, y: centerY };
      const startY = centerY - ((secondaryAccounts.length - 1) * rowSpacing) / 2;
      secondaryAccounts.forEach((n, idx) => {
        coords[n.id] = { x: 620, y: Math.round(startY + idx * rowSpacing) };
      });
    }

    if (rightExternalNodes.length > 0) {
      const startY = centerY - ((rightExternalNodes.length - 1) * rowSpacing) / 2;
      rightExternalNodes.forEach((n, idx) => {
        coords[n.id] = { x: 900, y: Math.round(startY + idx * rowSpacing) };
      });
    }

    const nodeLabels = {};
    nodes.forEach((n) => {
      nodeLabels[n.id] = n.label;
    });

    const savedPositions = loadSavedFlowPositions();
    const edgeSet = new Set(edges.map((e) => `${e.source}->${e.target}`));
    const pairCounts = {};
    edges.forEach((e) => {
      const key = `${e.source}->${e.target}`;
      pairCounts[key] = (pairCounts[key] || 0) + 1;
    });
    const pairSeen = {};

    const graphNodes = nodes.map((n) => {
      const defaultPos = coords[n.id] || { x: 480, y: centerY };
      const savedPos = savedPositions[n.id];
      const pos =
        savedPos && Number.isFinite(savedPos.x) && Number.isFinite(savedPos.y)
          ? savedPos
          : defaultPos;
      const isAccount = n.node_type === "account";
      return {
        name: n.id,
        x: pos.x,
        y: pos.y,
        cursor: "grab",
        symbol: "roundRect",
        symbolSize: isAccount ? [138, 46] : [142, 40],
        itemStyle: {
          color: isAccount ? (dark ? "#0f172a" : "#eff6ff") : cardBg,
          borderColor: isAccount ? (dark ? "#3b82f6" : "#2563eb") : borderCol,
          borderWidth: isAccount ? 2 : 1.5,
        },
        label: {
          show: true,
          color: textColor,
          fontWeight: isAccount ? "bold" : "normal",
          fontSize: 12,
          formatter: () => n.label,
        },
      };
    });

    currentGraphNodes = graphNodes;

    const graphLinks = edges.map((e) => {
      const pairKey = `${e.source}->${e.target}`;
      const sameDirCount = pairCounts[pairKey] || 1;
      const sameDirIdx = pairSeen[pairKey] || 0;
      pairSeen[pairKey] = sameDirIdx + 1;

      const hasReverse = edgeSet.has(`${e.target}->${e.source}`);
      const isAccountPair = e.source.startsWith("acc:") && e.target.startsWith("acc:");
      const baseCurve = hasReverse ? 0.2 : isAccountPair ? 0.14 : 0.06;
      const curveness =
        sameDirCount > 1
          ? Number((baseCurve + (sameDirIdx - (sameDirCount - 1) / 2) * 0.14).toFixed(2))
          : baseCurve;

      const color = kindColors[e.kind] || kindColors.transfer;
      const width = Math.max(2, Math.min(8, 2 + Math.log10(Math.max(1, e.value_cents / 100))));
      return {
        source: e.source,
        target: e.target,
        sourceLabel: nodeLabels[e.source] || e.source,
        targetLabel: nodeLabels[e.target] || e.target,
        value: e.value_cents,
        kind: e.kind,
        mapping_source: e.mapping_source,
        paired: e.paired,
        tx_count: e.tx_count,
        transactions: e.transactions || [],
        lineStyle: {
          color,
          width,
          type: e.paired ? "solid" : "dashed",
          curveness,
          opacity: 0.9,
        },
        label: {
          show: true,
          formatter: formatCents(e.value_cents),
          fontSize: 11,
          fontWeight: "bold",
          color: textColor,
          backgroundColor: dark ? "rgba(15, 23, 42, 0.82)" : "rgba(255, 255, 255, 0.88)",
          padding: [2, 6],
          borderRadius: 4,
        },
      };
    });

    accountFlowChart.setOption(
      {
        tooltip: {
          trigger: "item",
          backgroundColor: dark ? "#0f172a" : "#ffffff",
          borderColor: borderCol,
          textStyle: { color: textColor },
          formatter: (params) => {
            if (params.dataType === "edge") {
              const d = params.data;
              const src = nodeLabels[d.source] || d.source;
              const tgt = nodeLabels[d.target] || d.target;
              const status = d.paired ? "gepaart" : "ungepaart";
              const via = d.mapping_source ? `, via ${d.mapping_source}` : "";
              return `${src} → ${tgt}<br/><strong>${formatCents(d.value)}</strong> (${d.kind}, ${status}${via}, ${d.tx_count} Buchung(en))`;
            }
            return nodeLabels[params.name] || params.name;
          },
        },
        series: [
          {
            type: "graph",
            layout: "none",
            roam: true,
            animation: false,
            left: 70,
            right: 70,
            top: 45,
            bottom: 45,
            edgeSymbol: ["none", "arrow"],
            edgeSymbolSize: [4, 11],
            emphasis: { focus: "adjacency" },
            data: graphNodes,
            links: graphLinks,
          },
        ],
      },
      true
    );
    accountFlowChart.resize();
  }

  function renderAccountCards(accounts) {
    const grid = document.getElementById("account-cards-grid");
    if (!grid) return;
    grid.replaceChildren();

    accounts.forEach((acc) => {
      const card = el("div", "card account-card");
      const title = el("div", "account-card-title");
      title.appendChild(el("span", null, acc.account_name));
      title.appendChild(el("span", "hint", `${acc.tx_count} Buchung(en)`));
      card.appendChild(title);

      const metrics = el("div", "account-metrics");

      const inBox = document.createElement("div");
      inBox.appendChild(el("div", "account-metric-label", "Eingänge"));
      inBox.appendChild(el("div", "account-metric-value text-income", formatCents(acc.inflow_cents)));
      metrics.appendChild(inBox);

      const outBox = document.createElement("div");
      outBox.appendChild(el("div", "account-metric-label", "Abflüsse"));
      outBox.appendChild(el("div", "account-metric-value text-expense", formatCents(acc.outflow_cents)));
      metrics.appendChild(outBox);

      const netBox = document.createElement("div");
      netBox.appendChild(el("div", "account-metric-label", "Netto"));
      const netCls = acc.net_cents > 0 ? "text-income" : acc.net_cents < 0 ? "text-expense" : "";
      netBox.appendChild(el("div", `account-metric-value ${netCls}`, formatCents(acc.net_cents)));
      metrics.appendChild(netBox);

      card.appendChild(metrics);
      grid.appendChild(card);
    });
  }

  function renderUnpairedTransfers(items) {
    const tbody = document.getElementById("unpaired-tbody");
    const emptyEl = document.getElementById("unpaired-empty");
    const countEl = document.getElementById("unpaired-count");
    if (!tbody || !emptyEl) return;

    tbody.replaceChildren();
    if (countEl) countEl.textContent = `${items.length} offen`;

    if (items.length === 0) {
      emptyEl.classList.remove("hidden");
      return;
    }
    emptyEl.classList.add("hidden");

    items.forEach((tx) => {
      const tr = document.createElement("tr");
      tr.appendChild(el("td", null, tx.booking_date));
      tr.appendChild(el("td", null, tx.account_name));
      tr.appendChild(el("td", null, tx.counterparty || "—"));
      tr.appendChild(el("td", "sub-cell", tx.iban || "—"));
      tr.appendChild(el("td", null, tx.purpose || "—"));
      tr.appendChild(
        el(
          "td",
          `num ${tx.amount_cents >= 0 ? "text-income" : "text-expense"}`,
          formatCents(tx.amount_cents)
        )
      );
      const typeTd = document.createElement("td");
      typeTd.appendChild(createTxTypeBadge(tx.tx_type));
      tr.appendChild(typeTd);

      const actTd = el("td", "action-cell");
      const assignBtn = el("button", "btn btn-secondary btn-sm", "IBAN zuordnen");
      assignBtn.type = "button";
      assignBtn.addEventListener("click", () => {
        openAccountModal({
          name: tx.counterparty || (tx.tx_type === "savings" ? "Aktiendepot" : "Tagesgeld"),
          account_type: tx.tx_type === "savings" ? "brokerage" : "savings",
          iban: tx.iban || "",
          is_external_tracked: 1,
        });
      });
      actTd.appendChild(assignBtn);
      tr.appendChild(actTd);

      tbody.appendChild(tr);
    });
  }

  // --- Account Registry Modal ---
  const accountModal = document.getElementById("account-modal");
  const accountModalForm = document.getElementById("account-modal-form");

  function resetAccountForm(prefill = {}) {
    document.getElementById("acc-reg-id").value = prefill.id || "";
    document.getElementById("acc-reg-source-name").value =
      prefill.registered === false && prefill.name ? prefill.name : "";
    document.getElementById("acc-reg-name").value = prefill.name || "";
    document.getElementById("acc-reg-type").value = prefill.account_type || "checking";
    document.getElementById("acc-reg-iban").value = prefill.iban || "";
    document.getElementById("acc-reg-parent").value = prefill.parent_account || "";
    document.getElementById("acc-reg-opening-balance").value =
      prefill.opening_balance_cents !== null && prefill.opening_balance_cents !== undefined
        ? (Number(prefill.opening_balance_cents) / 100).toFixed(2).replace(".", ",")
        : "";
    document.getElementById("acc-reg-notes").value = prefill.notes || "";
    document.getElementById("acc-reg-external").checked = Boolean(prefill.is_external_tracked);
  }

  async function loadAccountsRegistry() {
    try {
      const data = await apiJson("/api/accounts");
      const accounts = data.accounts || [];
      const tbody = document.getElementById("accounts-registry-tbody");
      const parentDl = document.getElementById("parent-accounts-datalist");
      if (parentDl) {
        parentDl.replaceChildren();
        accounts.forEach((acc) => {
          const opt = document.createElement("option");
          opt.value = acc.name;
          parentDl.appendChild(opt);
        });
      }
      if (!tbody) return;
      tbody.replaceChildren();

      accounts.forEach((acc) => {
        const tr = document.createElement("tr");
        const nameTd = document.createElement("td");
        nameTd.appendChild(el("span", null, acc.name));
        if (!acc.registered) {
          nameTd.appendChild(el("span", "sub-cell", " (nur CSV)"));
        }
        if (acc.parent_account) {
          nameTd.appendChild(el("div", "sub-cell", `Alias → ${acc.parent_account}`));
        }
        tr.appendChild(nameTd);
        tr.appendChild(el("td", null, acc.account_type));
        tr.appendChild(el("td", "sub-cell", acc.iban || "—"));
        tr.appendChild(
          el(
            "td",
            "num sub-cell",
            acc.opening_balance_cents !== null && acc.opening_balance_cents !== undefined
              ? formatCents(acc.opening_balance_cents)
              : "—"
          )
        );

        const actTd = el("td", "action-cell");
        const editBtn = el("button", "btn btn-secondary btn-sm btn-icon-action", "✏️");
        editBtn.type = "button";
        editBtn.title = "Konto bearbeiten";
        editBtn.addEventListener("click", () => resetAccountForm(acc));
        actTd.appendChild(editBtn);

        if (acc.id) {
          const delBtn = el("button", "btn btn-danger btn-sm btn-icon-action", "🗑️");
          delBtn.type = "button";
          delBtn.title = "Konto-Eintrag löschen";
          delBtn.addEventListener("click", async () => {
            try {
              await apiJson(`/api/accounts/${acc.id}`, { method: "DELETE" });
              showToast("Konto-Eintrag gelöscht.");
              await Promise.all([loadAccountsRegistry(), loadAccountFlow()]);
            } catch (err) {
              showToast(`Löschen fehlgeschlagen: ${err.message}`, true);
            }
          });
          actTd.appendChild(delBtn);
        }

        tr.appendChild(actTd);
        tbody.appendChild(tr);
      });
    } catch (err) {
      showToast(`Konten konnten nicht geladen werden: ${err.message}`, true);
    }
  }

  function openAccountModal(prefill = {}) {
    resetAccountForm(prefill);
    accountModal.classList.remove("hidden");
    loadAccountsRegistry();
  }

  function closeAccountModal() {
    accountModal.classList.add("hidden");
  }

  const flowEdgeModal = document.getElementById("flow-edge-modal");
  function closeFlowEdgeModal() {
    if (flowEdgeModal) flowEdgeModal.classList.add("hidden");
  }

  function openFlowEdgeModal(edgeData) {
    if (!flowEdgeModal) return;
    const titleEl = document.getElementById("flow-edge-modal-title");
    const subEl = document.getElementById("flow-edge-modal-subtitle");
    const tbody = document.getElementById("flow-edge-tbody");
    const emptyEl = document.getElementById("flow-edge-empty");

    const src = edgeData.sourceLabel || edgeData.source;
    const tgt = edgeData.targetLabel || edgeData.target;
    const status = edgeData.paired ? "gepaart" : "ungepaart";
    const via = edgeData.mapping_source ? ` · via ${edgeData.mapping_source}` : "";

    titleEl.textContent = edgeData.title || `${src} → ${tgt}`;
    subEl.textContent =
      edgeData.subtitle || `Summe: ${formatCents(edgeData.value)} · ${edgeData.kind} · ${status}${via}`;

    let txs = Array.isArray(edgeData.transactions) ? edgeData.transactions : [];
    if (txs.length === 0 && lastAccountFlowData && Array.isArray(lastAccountFlowData.edges)) {
      const matched = lastAccountFlowData.edges.find(
        (e) =>
          e.source === edgeData.source &&
          e.target === edgeData.target &&
          (edgeData.kind == null || e.kind === edgeData.kind) &&
          (edgeData.mapping_source == null || e.mapping_source === edgeData.mapping_source) &&
          (edgeData.paired == null || e.paired === edgeData.paired)
      );
      if (matched && Array.isArray(matched.transactions)) {
        txs = matched.transactions;
      }
    }
    tbody.replaceChildren();
    if (txs.length === 0) {
      emptyEl.classList.remove("hidden");
    } else {
      emptyEl.classList.add("hidden");
      txs.forEach((tx) => {
        const tr = document.createElement("tr");
        tr.appendChild(el("td", null, tx.booking_date));
        tr.appendChild(el("td", null, tx.account_name));

        const cpTd = document.createElement("td");
        cpTd.appendChild(el("div", null, tx.counterparty || "—"));
        if (tx.iban) cpTd.appendChild(el("div", "sub-cell", tx.iban));
        tr.appendChild(cpTd);

        tr.appendChild(el("td", null, tx.purpose || "—"));
        tr.appendChild(el("td", null, tx.category || "Unkategorisiert"));
        tr.appendChild(
          el("td", `num ${tx.amount_cents >= 0 ? "text-income" : "text-expense"}`, formatCents(tx.amount_cents))
        );

        const typeTd = document.createElement("td");
        typeTd.appendChild(createTxTypeBadge(tx.tx_type));
        tr.appendChild(typeTd);

        tbody.appendChild(tr);
      });
    }

    flowEdgeModal.classList.remove("hidden");
  }

  const closeFlowEdgeBtn = document.getElementById("btn-close-flow-edge-modal");
  if (closeFlowEdgeBtn) closeFlowEdgeBtn.addEventListener("click", closeFlowEdgeModal);
  if (flowEdgeModal) {
    flowEdgeModal.querySelector(".modal-backdrop").addEventListener("click", closeFlowEdgeModal);
  }

  const resetFlowLayoutBtn = document.getElementById("btn-reset-flow-layout");
  if (resetFlowLayoutBtn) {
    resetFlowLayoutBtn.addEventListener("click", () => {
      try {
        localStorage.removeItem(FLOW_POSITIONS_STORAGE_KEY);
      } catch {
        // ignore
      }
      renderAccountFlowChart(lastAccountFlowData);
      showToast("Knoten-Positionen zurückgesetzt.");
    });
  }

  document.getElementById("btn-manage-accounts").addEventListener("click", () => openAccountModal());
  document.getElementById("btn-close-account-modal").addEventListener("click", closeAccountModal);
  document.getElementById("btn-reset-account-form").addEventListener("click", () => resetAccountForm());
  accountModal.querySelector(".modal-backdrop").addEventListener("click", closeAccountModal);

  accountModalForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const idVal = document.getElementById("acc-reg-id").value;
    const sourceNameVal = document.getElementById("acc-reg-source-name").value.trim();
    const openingRaw = document.getElementById("acc-reg-opening-balance").value;
    const openingCents = parseEuroToCents(openingRaw);
    if (Number.isNaN(openingCents)) {
      showToast("Ungültiger Startsaldo (z. B. 2500,00).", true);
      return;
    }
    const payload = {
      id: idVal ? Number(idVal) : null,
      name: document.getElementById("acc-reg-name").value.trim(),
      source_name: sourceNameVal || null,
      account_type: document.getElementById("acc-reg-type").value,
      iban: document.getElementById("acc-reg-iban").value.trim() || null,
      parent_account: document.getElementById("acc-reg-parent").value.trim() || null,
      opening_balance_cents: openingCents,
      notes: document.getElementById("acc-reg-notes").value.trim() || null,
      is_external_tracked: document.getElementById("acc-reg-external").checked ? 1 : 0,
    };

    try {
      await apiJson("/api/accounts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      showToast("Konto gespeichert.");
      resetAccountForm();
      await Promise.all([loadAccountsRegistry(), loadAccountFlow(), loadAnalytics()]);
    } catch (err) {
      showToast(`Konto konnte nicht gespeichert werden: ${err.message}`, true);
    }
  });

  // --- Tab 2: CSV Import & Uncategorized Cleanup ---
  const dropZone = document.getElementById("drop-zone");
  const fileInput = document.getElementById("csv-file");
  const fileNameEl = document.getElementById("selected-file-name");

  function updateSelectedFileLabel() {
    const file = fileInput.files && fileInput.files[0];
    fileNameEl.textContent = file ? `${file.name} (${Math.round(file.size / 1024)} KB)` : "Keine Datei ausgewählt";
  }

  fileInput.addEventListener("change", updateSelectedFileLabel);
  dropZone.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropZone.classList.add("dragover");
  });
  dropZone.addEventListener("dragleave", () => dropZone.classList.remove("dragover"));
  dropZone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropZone.classList.remove("dragover");
    if (e.dataTransfer && e.dataTransfer.files.length > 0) {
      fileInput.files = e.dataTransfer.files;
      updateSelectedFileLabel();
    }
  });

  document.getElementById("import-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const file = fileInput.files && fileInput.files[0];
    if (!file) {
      showToast("Bitte zuerst eine CSV-Datei auswählen.", true);
      return;
    }

    const formData = new FormData();
    formData.append("file", file);
    formData.append("account_name", document.getElementById("account-name").value.trim() || "Girokonto");
    formData.append("profile_name", document.getElementById("profile-name").value || "default_de");

    const resultBox = document.getElementById("import-result");
    resultBox.classList.add("hidden");
    resultBox.classList.remove("error");

    try {
      const res = await apiJson("/api/import", { method: "POST", body: formData });
      const rulesApplied = (res.rules_applied && res.rules_applied.categorized) || 0;
      let msg = `Import abgeschlossen: ${res.inserted} neu, ${res.skipped} Duplikate übersprungen`;
      if (res.ignored) msg += `, ${res.ignored} vorgemerkt ignoriert`;
      msg += `, ${rulesApplied} direkt per Regel kategorisiert.`;
      if (res.errors && res.errors.length > 0) {
        msg += ` (${res.errors.length} Zeilen mit Fehlern)`;
      }
      resultBox.textContent = msg;
      resultBox.classList.remove("hidden");

      await Promise.all([loadUncategorized(), loadCategories(), loadAnalytics()]);
      showToast("CSV erfolgreich importiert.");
    } catch (err) {
      resultBox.textContent = `Import fehlgeschlagen: ${err.message}`;
      resultBox.classList.add("error");
      resultBox.classList.remove("hidden");
    }
  });

  function createTxTypeSelect(selectedType) {
    const sel = document.createElement("select");
    [
      ["expense", "Ausgabe (expense)"],
      ["income", "Einnahme (income)"],
      ["savings", "Sparen / Investments (savings)"],
      ["transfer", "Umbuchung (transfer)"],
    ].forEach(([val, label]) => {
      const opt = el("option", null, label);
      opt.value = val;
      if (val === selectedType) opt.selected = true;
      sel.appendChild(opt);
    });
    return sel;
  }

  function createTxTypeBadge(txType) {
    const known = ["income", "expense", "savings", "transfer"];
    const cls = known.includes(txType) ? `pill pill-type-${txType}` : "pill";
    const labels = {
      savings: "Sparen (savings)",
    };
    return el("span", cls, labels[txType] || txType);
  }

  async function loadUncategorized() {
    try {
      const data = await apiJson("/api/transactions?status=uncategorized");
      const txs = data.transactions || [];
      updateUncatBadge(txs.length);

      const tbody = document.getElementById("uncategorized-tbody");
      const emptyEl = document.getElementById("uncategorized-empty");
      tbody.replaceChildren();

      if (txs.length === 0) {
        emptyEl.classList.remove("hidden");
        return;
      }
      emptyEl.classList.add("hidden");

      txs.forEach((tx) => {
        const tr = document.createElement("tr");
        tr.appendChild(el("td", null, tx.booking_date));
        tr.appendChild(el("td", null, tx.account_name));

        const cpTd = document.createElement("td");
        cpTd.appendChild(el("div", null, tx.counterparty || "—"));
        if (tx.iban) {
          cpTd.appendChild(el("div", "sub-cell", tx.iban));
        }
        tr.appendChild(cpTd);

        tr.appendChild(el("td", null, tx.purpose || "—"));

        const amtTd = el(
          "td",
          `num ${tx.amount_cents >= 0 ? "text-income" : "text-expense"}`,
          formatCents(tx.amount_cents)
        );
        tr.appendChild(amtTd);

        const catTd = document.createElement("td");
        const catInput = document.createElement("input");
        catInput.type = "text";
        catInput.name = `tx-category-${tx.id}`;
        catInput.setAttribute("list", "categories-datalist");
        catInput.setAttribute("autocomplete", "off");
        catInput.setAttribute("autocorrect", "off");
        catInput.setAttribute("spellcheck", "false");
        catInput.placeholder = "Kategorie…";
        catInput.value = tx.category || "";
        catTd.appendChild(catInput);
        tr.appendChild(catTd);

        const typeTd = document.createElement("td");
        const typeSel = createTxTypeSelect(tx.tx_type);
        typeTd.appendChild(typeSel);
        tr.appendChild(typeTd);

        catInput.addEventListener("input", () => {
          if (catInput.value.trim().toLowerCase() === "umbuchung") {
            typeSel.value = "transfer";
          }
        });
        typeSel.addEventListener("change", () => {
          if (typeSel.value === "transfer" && !catInput.value.trim()) {
            catInput.value = "Umbuchung";
          }
        });

        const actionTd = el("td", "action-cell");
        const saveBtn = el("button", "btn btn-secondary btn-sm", "Nur hier speichern");
        saveBtn.type = "button";
        saveBtn.addEventListener("click", async () => {
          const category = catInput.value.trim();
          const txType = typeSel.value;
          if (!category && txType !== "transfer") {
            showToast("Bitte eine Kategorie eingeben.", true);
            catInput.focus();
            return;
          }
          try {
            await apiJson(`/api/transactions/${tx.id}`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                category: category || "Umbuchung",
                tx_type: txType,
              }),
            });
            showToast("Buchung manuell gespeichert.");
            await Promise.all([loadUncategorized(), loadCategories(), loadAnalytics()]);
          } catch (err) {
            showToast(`Fehler: ${err.message}`, true);
          }
        });

        const ruleBtn = el("button", "btn btn-primary btn-sm", "Als Regel merken");
        ruleBtn.type = "button";
        ruleBtn.addEventListener("click", () => {
          openRuleModalFromTx(tx, catInput.value.trim(), typeSel.value);
        });

        actionTd.appendChild(saveBtn);
        actionTd.appendChild(ruleBtn);
        tr.appendChild(actionTd);

        tbody.appendChild(tr);
      });
    } catch (err) {
      showToast(`Fehler beim Laden: ${err.message}`, true);
    }
  }

  document.getElementById("btn-refresh-uncategorized").addEventListener("click", loadUncategorized);

  // --- Rule Modal & Preview ---
  const modal = document.getElementById("rule-modal");
  const modalForm = document.getElementById("rule-modal-form");

  function openRuleModalFromTx(tx, category, txType) {
    document.getElementById("rule-modal-title").textContent = "Als Regel merken";
    if (tx.iban) {
      document.getElementById("rule-field").value = "iban";
      document.getElementById("rule-type").value = "exact";
      document.getElementById("rule-pattern").value = tx.iban;
      document.getElementById("rule-priority").value = "20";
    } else if (tx.counterparty) {
      document.getElementById("rule-field").value = "counterparty";
      document.getElementById("rule-type").value = "contains";
      document.getElementById("rule-pattern").value = tx.counterparty;
      document.getElementById("rule-priority").value = "50";
    } else {
      document.getElementById("rule-field").value = "purpose";
      document.getElementById("rule-type").value = "contains";
      document.getElementById("rule-pattern").value = tx.purpose || "";
      document.getElementById("rule-priority").value = "60";
    }
    document.getElementById("rule-name").value = tx.counterparty || category || "";
    document.getElementById("rule-category").value = category || (txType === "transfer" ? "Umbuchung" : "");
    document.getElementById("rule-tx-type").value = txType || "expense";
    document.getElementById("rule-overwrite-manual").checked = false;

    modal.classList.remove("hidden");
    runRulePreview();
  }

  function openEmptyRuleModal() {
    document.getElementById("rule-modal-title").textContent = "Neue Regel anlegen";
    document.getElementById("rule-name").value = "";
    document.getElementById("rule-priority").value = "50";
    document.getElementById("rule-field").value = "counterparty";
    document.getElementById("rule-type").value = "contains";
    document.getElementById("rule-pattern").value = "";
    document.getElementById("rule-category").value = "";
    document.getElementById("rule-tx-type").value = "expense";
    document.getElementById("rule-overwrite-manual").checked = false;
    document.getElementById("rule-preview-summary").textContent = "Pattern eingeben und Vorschau prüfen.";
    document.getElementById("rule-preview-list").replaceChildren();
    document.getElementById("overwrite-manual-wrap").classList.add("hidden");

    modal.classList.remove("hidden");
  }

  function closeRuleModal() {
    modal.classList.add("hidden");
  }

  document.getElementById("btn-close-modal").addEventListener("click", closeRuleModal);
  document.getElementById("btn-cancel-modal").addEventListener("click", closeRuleModal);
  modal.querySelector(".modal-backdrop").addEventListener("click", closeRuleModal);

  async function runRulePreview() {
    const pattern = document.getElementById("rule-pattern").value.trim();
    const summaryEl = document.getElementById("rule-preview-summary");
    const listEl = document.getElementById("rule-preview-list");
    const overwriteWrap = document.getElementById("overwrite-manual-wrap");
    listEl.replaceChildren();

    if (!pattern) {
      summaryEl.textContent = "Bitte ein Pattern eingeben.";
      overwriteWrap.classList.add("hidden");
      return;
    }

    try {
      const res = await apiJson("/api/rules/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          match_field: document.getElementById("rule-field").value,
          match_type: document.getElementById("rule-type").value,
          pattern,
          target_category: document.getElementById("rule-category").value.trim() || "Vorschau",
          target_tx_type: document.getElementById("rule-tx-type").value,
        }),
      });

      summaryEl.textContent =
        `Trifft auf ${res.total_matches} bestehende Buchung(en) zu ` +
        `(${res.non_manual_matches} nicht-manuell, ${res.manual_conflicts} manuelle Konflikte).`;

      overwriteWrap.classList.toggle("hidden", res.manual_conflicts === 0);

      (res.sample_transactions || []).slice(0, 8).forEach((tx) => {
        const li = document.createElement("li");
        const manualTag = tx.category_source === "manual" ? " [MANUELL]" : "";
        li.textContent = `${tx.booking_date} · ${tx.counterparty || "—"} · ${formatCents(tx.amount_cents)}${manualTag}`;
        listEl.appendChild(li);
      });
    } catch (err) {
      summaryEl.textContent = `Vorschau-Fehler: ${err.message}`;
      overwriteWrap.classList.add("hidden");
    }
  }

  document.getElementById("btn-run-preview").addEventListener("click", runRulePreview);
  ["rule-field", "rule-type"].forEach((id) => {
    document.getElementById(id).addEventListener("change", runRulePreview);
  });
  document.getElementById("rule-category").addEventListener("input", (e) => {
    if (e.target.value.trim().toLowerCase() === "umbuchung") {
      document.getElementById("rule-tx-type").value = "transfer";
    }
  });
  document.getElementById("rule-tx-type").addEventListener("change", (e) => {
    const catEl = document.getElementById("rule-category");
    if (e.target.value === "transfer" && !catEl.value.trim()) {
      catEl.value = "Umbuchung";
    }
  });

  modalForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      name: document.getElementById("rule-name").value.trim() || null,
      priority: Number(document.getElementById("rule-priority").value) || 50,
      match_field: document.getElementById("rule-field").value,
      match_type: document.getElementById("rule-type").value,
      pattern: document.getElementById("rule-pattern").value.trim(),
      target_category: document.getElementById("rule-category").value.trim(),
      target_tx_type: document.getElementById("rule-tx-type").value,
      active: 1,
      apply_immediately: true,
      overwrite_manual: document.getElementById("rule-overwrite-manual").checked,
    };

    try {
      const res = await apiJson("/api/rules", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      closeRuleModal();
      const catCount = (res.apply_stats && res.apply_stats.categorized) || 0;
      showToast(`Regel gespeichert (${catCount} Buchungen aktualisiert).`);
      await Promise.all([
        loadUncategorized(),
        loadRules(),
        loadAllTransactions(),
        loadCategories(),
        loadAnalytics(),
      ]);
    } catch (err) {
      showToast(`Regel konnte nicht gespeichert werden: ${err.message}`, true);
    }
  });

  // --- Tab 3: Rules & All Transactions ---
  document.getElementById("btn-new-rule").addEventListener("click", openEmptyRuleModal);

  document.getElementById("btn-apply-all-rules").addEventListener("click", async () => {
    const overwriteEl = document.getElementById("apply-overwrite-manual");
    const overwriteManual = Boolean(overwriteEl && overwriteEl.checked);
    if (
      overwriteManual &&
      !window.confirm(
        "Warnung: Manuell kategorisierte Buchungen werden durch passende Regeln überschrieben. Wirklich fortfahren?"
      )
    ) {
      return;
    }

    try {
      const res = await apiJson("/api/rules/apply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ only_uncategorized: false, overwrite_manual: overwriteManual }),
      });
      if (overwriteEl) overwriteEl.checked = false;
      showToast(
        `Regeln angewendet: ${res.categorized} kategorisiert, ${res.reset_to_uncategorized} zurückgesetzt.`
      );
      await Promise.all([loadUncategorized(), loadAllTransactions(), loadAnalytics()]);
    } catch (err) {
      showToast(`Fehler: ${err.message}`, true);
    }
  });

  async function loadRules() {
    try {
      const data = await apiJson("/api/rules");
      const rules = data.rules || [];
      const tbody = document.getElementById("rules-tbody");
      const emptyEl = document.getElementById("rules-empty");
      tbody.replaceChildren();

      if (rules.length === 0) {
        emptyEl.classList.remove("hidden");
        return;
      }
      emptyEl.classList.add("hidden");

      rules.forEach((rule) => {
        const tr = document.createElement("tr");
        tr.appendChild(el("td", null, rule.priority));
        tr.appendChild(el("td", null, rule.name || "—"));
        tr.appendChild(el("td", null, rule.match_field));
        tr.appendChild(el("td", null, rule.match_type));
        tr.appendChild(el("td", null, rule.pattern));
        tr.appendChild(el("td", null, rule.target_category));
        const ruleTypeTd = document.createElement("td");
        ruleTypeTd.appendChild(createTxTypeBadge(rule.target_tx_type));
        tr.appendChild(ruleTypeTd);

        const activeTd = document.createElement("td");
        const activeCb = document.createElement("input");
        activeCb.type = "checkbox";
        activeCb.checked = rule.active === 1;
        activeCb.addEventListener("change", async () => {
          try {
            await apiJson(`/api/rules/${rule.id}`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ active: activeCb.checked ? 1 : 0 }),
            });
            showToast(activeCb.checked ? "Regel aktiviert." : "Regel deaktiviert.");
          } catch (err) {
            activeCb.checked = !activeCb.checked;
            showToast(`Fehler: ${err.message}`, true);
          }
        });
        activeTd.appendChild(activeCb);
        tr.appendChild(activeTd);

        const delTd = document.createElement("td");
        const delBtn = el("button", "btn btn-danger btn-sm btn-icon-action", "🗑️");
        delBtn.type = "button";
        delBtn.title = "Regel löschen";
        delBtn.setAttribute("aria-label", "Regel löschen");
        delBtn.addEventListener("click", async () => {
          try {
            await apiJson(`/api/rules/${rule.id}`, { method: "DELETE" });
            showToast("Regel gelöscht.");
            loadRules();
          } catch (err) {
            showToast(`Löschen fehlgeschlagen: ${err.message}`, true);
          }
        });
        delTd.appendChild(delBtn);
        tr.appendChild(delTd);

        tbody.appendChild(tr);
      });
    } catch (err) {
      showToast(`Regeln konnten nicht geladen werden: ${err.message}`, true);
    }
  }

  async function loadAllTransactions() {
    const params = new URLSearchParams();
    const search = document.getElementById("tx-search").value.trim();
    const month = document.getElementById("tx-month").value;
    const txType = document.getElementById("tx-type-filter").value;
    const status = document.getElementById("tx-status-filter").value;

    if (search) params.set("search", search);
    if (month) params.set("month", month);
    if (txType) params.set("tx_type", txType);
    if (status) params.set("status", status);

    try {
      const qs = params.toString();
      const data = await apiJson(`/api/transactions${qs ? `?${qs}` : ""}`);
      const txs = data.transactions || [];
      document.getElementById("all-tx-count").textContent = `${txs.length} Buchung(en)`;

      const tbody = document.getElementById("all-tx-tbody");
      const emptyEl = document.getElementById("all-tx-empty");
      tbody.replaceChildren();

      if (txs.length === 0) {
        emptyEl.classList.remove("hidden");
        return;
      }
      emptyEl.classList.add("hidden");

      txs.forEach((tx) => {
        const tr = document.createElement("tr");
        tr.appendChild(el("td", null, tx.booking_date));
        tr.appendChild(el("td", null, tx.account_name));

        const cpTd = document.createElement("td");
        cpTd.appendChild(el("div", null, tx.counterparty || "—"));
        if (tx.iban) cpTd.appendChild(el("div", "sub-cell", tx.iban));
        tr.appendChild(cpTd);

        tr.appendChild(el("td", null, tx.purpose || "—"));
        tr.appendChild(
          el("td", `num ${tx.amount_cents >= 0 ? "text-income" : "text-expense"}`, formatCents(tx.amount_cents))
        );
        const catTd = el("td", null, tx.category || "Unkategorisiert");
        tr.appendChild(catTd);

        const typeTd = document.createElement("td");
        typeTd.appendChild(createTxTypeBadge(tx.tx_type));
        tr.appendChild(typeTd);

        const srcTd = document.createElement("td");
        const pillClass = `pill pill-${tx.category_source}`;
        srcTd.appendChild(el("span", pillClass, tx.category_source));
        tr.appendChild(srcTd);

        const actionTd = el("td", "action-cell");

        function renderReadActions() {
          catTd.textContent = tx.category || "Unkategorisiert";
          typeTd.replaceChildren(createTxTypeBadge(tx.tx_type));
          actionTd.replaceChildren();

          const editBtn = el("button", "btn btn-secondary btn-sm btn-icon-action", "✏️");
          editBtn.type = "button";
          editBtn.title = "Buchung bearbeiten";
          editBtn.setAttribute("aria-label", "Buchung bearbeiten");
          editBtn.addEventListener("click", enterEditMode);

          const delBtn = el("button", "btn btn-danger btn-sm btn-icon-action", "🗑️");
          delBtn.type = "button";
          delBtn.title = "Buchung löschen";
          delBtn.setAttribute("aria-label", "Buchung löschen");
          delBtn.addEventListener("click", async () => {
            const label = tx.counterparty || tx.purpose || tx.booking_date;
            if (!window.confirm(`Buchung „${label}“ (${formatCents(tx.amount_cents)}) wirklich löschen?`)) {
              return;
            }
            try {
              await apiJson(`/api/transactions/${tx.id}`, { method: "DELETE" });
              showToast("Buchung gelöscht.");
              await Promise.all([loadAllTransactions(), loadUncategorized(), loadAnalytics()]);
            } catch (err) {
              showToast(`Löschen fehlgeschlagen: ${err.message}`, true);
            }
          });

          actionTd.appendChild(editBtn);
          actionTd.appendChild(delBtn);
        }

        function enterEditMode() {
          const catInput = document.createElement("input");
          catInput.type = "text";
          catInput.name = `edit-tx-category-${tx.id}`;
          catInput.setAttribute("list", "categories-datalist");
          catInput.setAttribute("autocomplete", "off");
          catInput.setAttribute("autocorrect", "off");
          catInput.setAttribute("spellcheck", "false");
          catInput.placeholder = "Kategorie…";
          catInput.value = tx.category || "";

          const typeSel = createTxTypeSelect(tx.tx_type);
          catInput.addEventListener("input", () => {
            if (catInput.value.trim().toLowerCase() === "umbuchung") {
              typeSel.value = "transfer";
            }
          });
          typeSel.addEventListener("change", () => {
            if (typeSel.value === "transfer" && !catInput.value.trim()) {
              catInput.value = "Umbuchung";
            }
          });

          catTd.replaceChildren(catInput);
          typeTd.replaceChildren(typeSel);

          const saveBtn = el("button", "btn btn-primary btn-sm", "Speichern");
          saveBtn.type = "button";
          saveBtn.addEventListener("click", async () => {
            const category = catInput.value.trim();
            const txType = typeSel.value;
            if (!category && txType !== "transfer") {
              showToast("Bitte eine Kategorie eingeben.", true);
              catInput.focus();
              return;
            }
            try {
              await apiJson(`/api/transactions/${tx.id}`, {
                method: "PATCH",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                  category: category || "Umbuchung",
                  tx_type: txType,
                }),
              });
              showToast("Buchung aktualisiert.");
              await Promise.all([
                loadAllTransactions(),
                loadUncategorized(),
                loadCategories(),
                loadAnalytics(),
              ]);
            } catch (err) {
              showToast(`Speichern fehlgeschlagen: ${err.message}`, true);
            }
          });

          const cancelBtn = el("button", "btn btn-secondary btn-sm", "Abbrechen");
          cancelBtn.type = "button";
          cancelBtn.addEventListener("click", renderReadActions);

          actionTd.replaceChildren(saveBtn, cancelBtn);
          catInput.focus();
        }

        renderReadActions();
        tr.appendChild(actionTd);

        tbody.appendChild(tr);
      });
    } catch (err) {
      showToast(`Buchungen konnten nicht geladen werden: ${err.message}`, true);
    }
  }

  let searchTimer = null;
  document.getElementById("tx-search").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(loadAllTransactions, 200);
  });
  ["tx-month", "tx-type-filter", "tx-status-filter"].forEach((id) => {
    document.getElementById(id).addEventListener("change", loadAllTransactions);
  });
  document.getElementById("btn-tx-filter-reset").addEventListener("click", () => {
    document.getElementById("tx-search").value = "";
    document.getElementById("tx-month").value = "";
    document.getElementById("tx-type-filter").value = "";
    document.getElementById("tx-status-filter").value = "";
    loadAllTransactions();
  });

  // --- Manual Transaction Modal (+ Buchung) ---
  const txModal = document.getElementById("tx-modal");
  const txModalForm = document.getElementById("tx-modal-form");
  const newTxBtn = document.getElementById("btn-new-tx");

  function openTxModal() {
    if (!txModal || !txModalForm) return;
    txModalForm.reset();
    const todayIso = new Date().toISOString().slice(0, 10);
    document.getElementById("tx-create-date").value = todayIso;
    document.getElementById("tx-create-account").value = "Bargeld";
    document.getElementById("tx-create-type").value = "expense";
    txModal.classList.remove("hidden");
    loadAccountsRegistry();
    document.getElementById("tx-create-amount").focus();
  }

  function closeTxModal() {
    if (txModal) txModal.classList.add("hidden");
  }

  if (newTxBtn) newTxBtn.addEventListener("click", openTxModal);
  const closeTxBtn = document.getElementById("btn-close-tx-modal");
  if (closeTxBtn) closeTxBtn.addEventListener("click", closeTxModal);
  const cancelTxBtn = document.getElementById("btn-cancel-tx-modal");
  if (cancelTxBtn) cancelTxBtn.addEventListener("click", closeTxModal);
  if (txModal) {
    txModal.querySelector(".modal-backdrop").addEventListener("click", closeTxModal);
  }

  if (txModalForm) {
    txModalForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const txType = document.getElementById("tx-create-type").value;
      const rawAmount = document.getElementById("tx-create-amount").value;
      let amountCents = parseEuroToCents(rawAmount);
      if (amountCents === null || Number.isNaN(amountCents) || amountCents === 0) {
        showToast("Bitte einen gültigen Betrag ungleich 0 eingeben (z. B. 24,50).", true);
        return;
      }
      if ((txType === "expense" || txType === "savings") && amountCents > 0) {
        amountCents = -amountCents;
      } else if (txType === "income" && amountCents < 0) {
        amountCents = Math.abs(amountCents);
      }

      const payload = {
        booking_date: document.getElementById("tx-create-date").value,
        account_name: document.getElementById("tx-create-account").value.trim(),
        tx_type: txType,
        amount_cents: amountCents,
        counterparty: document.getElementById("tx-create-counterparty").value.trim() || null,
        category: document.getElementById("tx-create-category").value.trim() || null,
        purpose: document.getElementById("tx-create-purpose").value.trim() || null,
      };

      try {
        await apiJson("/api/transactions", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        closeTxModal();
        showToast("Manuelle Buchung gespeichert.");
        await Promise.all([
          loadAllTransactions(),
          loadUncategorized(),
          loadCategories(),
          loadAnalytics(),
          loadAccountFlow(),
        ]);
      } catch (err) {
        showToast(`Buchung konnte nicht gespeichert werden: ${err.message}`, true);
      }
    });
  }

  // --- Initial Boot ---
  async function init() {
    await Promise.all([loadCategories(), loadProfiles()]);
    await loadAnalytics();
  }

  init();
})();
