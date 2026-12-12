const byId = (id) => document.getElementById(id);
const number = new Intl.NumberFormat("zh-CN");
const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
});
const phases = {
  catalogue: ["查询档案目录", "正在确认下一批的场数和磁带用量。"],
  submitted: ["请求已提交", "等待 ECMWF MARS 接收数据订单。"],
  queued: ["MARS 排队中", "ECMWF 已接收请求，等待档案服务分配资源。"],
  processing: ["MARS 正在处理", "ECMWF 正在准备该批预报数据。"],
  ready: ["服务端数据已就绪", "等待传输开始。"],
  transferring: ["正在下载", "本批核验后计入全年进度。"],
  validation: ["GRIB 核验中", "正在核对起报、字段和网格。"],
  preflight: ["正在检查环境", "正在检查下载环境和磁盘空间。"],
  merging: ["正在合并年度文件", "全年起报已齐，正在生成并核验年度 GRIB。"],
  verified: ["年度文件已核验", "全年归档文件已生成。"],
  error: ["下载异常", "请查看本机下载进程的错误日志。"],
  waiting: ["等待前序任务", "队列会在前序任务核验后启动。"],
  sampling: ["海运资料试取中", "正在取样估算全年归档所需空间。"],
  paused: ["已暂停", "海运全年归档空间待确认。"],
  idle: ["下载进程未运行", "显示本机已保存的下载结果。"],
  unknown: ["运行状态不可用", "当前无法读取下载锁。"],
};
const batchStates = { verified: "已核验", listed: "目录已返回", incomplete: "待核对场数", error: "批次失败" };
const timingFields = [
  ["catalogue", "目录查询"], ["prefetch", "提前提交"], ["queue", "提交至处理"],
  ["processing", "服务端处理"], ["pickup_wait", "接手后等就绪"], ["pickup", "就绪后等传输"],
  ["transferring", "传输"], ["validation", "本地核验"],
];
const liveTimer = { catalogue: "catalogue", submitted: "queue", queued: "queue",
  processing: "processing", transferring: "transferring", validation: "validation" };
const yearStates = { verified: "已完成", catalogue: "查档案", preflight: "环境检查", processing: "远端处理",
  queued: "远端排队", submitted: "已提交", ready: "待传输", transferring: "下载中", validation: "核验中",
  merging: "合并中", waiting: "待前序完成", sampling: "试取中", paused: "已暂停", idle: "未运行",
  error: "异常", unknown: "状态不明" };
const partNames = { surface: "大气单层", pressure: "大气等压面", wave: "海浪单层" };

function text(id, value) {
  const node = byId(id);
  if (node.textContent !== String(value)) node.textContent = value;
}

function bytes(value) {
  if (value == null) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (value >= 1000 && i < units.length - 1) {
    value /= 1000;
    i += 1;
  }
  return `${value.toFixed(i ? 2 : 0)} ${units[i]}`;
}

function speed(value) {
  return value == null ? "—" : `${bytes(value)}/s`;
}

function formatBatch(batch) {
  if (!batch) return "—";
  const [start, end] = batch.split("_");
  const at = (tag) => `${tag.slice(4, 6)}-${tag.slice(6, 8)} ${tag.slice(8, 10)}:00`;
  return start === end ? at(start) : `${at(start)} → ${at(end)}`;
}

function duration(value) {
  if (value == null) return "—";
  if (value < 60) return `${value.toFixed(1)} 秒`;
  const rounded = Math.round(value);
  const hours = Math.floor(rounded / 3600);
  const minutes = Math.floor(rounded / 60) % 60;
  const seconds = rounded % 60;
  return `${hours ? `${hours}时` : ""}${minutes}分${seconds}秒`;
}

function element(tag, value, className) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value != null) node.textContent = value;
  return node;
}

function renderMonths(months) {
  byId("month-grid").replaceChildren(...months.map(({ month, verified, total }) => {
    const tile = element("div", null, "month");
    const bar = element("progress");
    bar.max = total;
    bar.value = verified;
    bar.setAttribute("aria-label", `${month} 月已核验起报`);
    tile.append(element("strong", `${month}月`), bar, element("span", `${verified}/${total}`));
    return tile;
  }));
}

function statusLabel(state) {
  return batchStates[state] || phases[state]?.[0] || phases.unknown[0];
}

function stateBadge(state) {
  const badge = element("span", statusLabel(state), "row-state");
  badge.dataset.state = state;
  return badge;
}

function phaseTimings(timing, runningPhase) {
  const grid = element("dl", null, "timing-grid");
  for (const [key, label] of timingFields) {
    const slot = element("div");
    const active = runningPhase === key;
    if (active) slot.dataset.current = "true";
    const value = element("dd", timing[key] == null ? "未记录" : duration(timing[key]));
    slot.append(element("dt", active ? `${label}中` : label), value);
    grid.append(slot);
  }
  return grid;
}

function batchMeta(batch) {
  return [batch.cycles == null ? null : `${number.format(batch.cycles)} 次起报`,
    batch.fields == null ? null : `${number.format(batch.fields)} 场`,
    batch.tapes == null ? null : `${batch.tapes} 盘磁带`,
    batch.bytes == null ? null : bytes(batch.bytes)].filter(Boolean).join(" · ");
}

function renderTransfer(transfer) {
  byId("active-transfer").hidden = !transfer;
  if (!transfer) return;
  const percent = transfer.total_bytes ? Math.min(100, 100 * transfer.downloaded_bytes / transfer.total_bytes) : 0;
  text("transfer-batch", `${formatBatch(transfer.batch)} UTC`);
  text("transfer-percent", `${percent.toFixed(1)}%`);
  byId("transfer-progress").value = percent;
  text("transfer-bytes", `${bytes(transfer.downloaded_bytes)} / ${bytes(transfer.total_bytes)}`);
  text("transfer-speed", speed(transfer.speed_bytes_s));
  text("transfer-eta", transfer.eta_s == null ? "剩余时间 —" : `约剩 ${duration(transfer.eta_s)}`);
}

let lastBatches;
let allBatches = [];
let cutover = "";
let year;
let group;
let part;
let pinned = null;
const yearCards = new Map();
const groupCards = new Map();
const followYear = byId("follow-year");
const monthFilter = byId("batch-month");
const productFilter = byId("product-select");
for (let month = 1; month <= 12; month += 1) {
  const option = element("option", `${month} 月`);
  option.value = String(month);
  monthFilter.append(option);
}

function renderGroups(data) {
  text("groups-heading", `${data.overview_year} 年分组进度`);
  for (const item of data.groups) {
    if (!groupCards.has(item.group)) {
      const button = element("button", null, "year-card");
      button.type = "button";
      const top = element("span", null, "year-card-top");
      const status = element("span", null, "row-state");
      const counts = element("span", null, "year-counts");
      const bar = element("progress");
      bar.setAttribute("aria-label", `${item.label}核验进度`);
      top.append(element("strong", item.label), status);
      button.append(top, bar, counts);
      button.addEventListener("click", () => selectTask({ group: item.group, year: Number(button.dataset.year) }));
      byId("group-grid").append(button);
      groupCards.set(item.group, { button, status, counts, bar });
    }
    const { button, status, counts, bar } = groupCards.get(item.group);
    const label = yearStates[item.state] || yearStates.unknown;
    const active = item.group === data.active_group;
    const unit = item.products > 1 ? "产品起报" : "次起报";
    button.dataset.year = item.year;
    button.dataset.selected = String(item.group === data.group);
    button.dataset.active = String(active);
    button.setAttribute("aria-pressed", String(item.group === data.group));
    button.setAttribute("aria-label", `${item.year} 年${item.label}${active ? "，当前任务" : ""}，${label}，已核验 ${item.verified}/${item.total} ${unit}`);
    status.dataset.state = item.state;
    status.textContent = label;
    counts.textContent = `${number.format(item.verified)} / ${number.format(item.total)} ${unit}`;
    bar.max = item.total;
    bar.value = item.verified;
  }
}

function renderProducts(products, selected) {
  byId("product-filter").hidden = products.length < 2;
  const options = products.map(item => {
    const option = element("option", `${partNames[item.part]} · ${yearStates[item.state]}`);
    option.value = item.part;
    return option;
  });
  if ([...productFilter.options].map(option => option.text).join() !== options.map(option => option.text).join()) {
    productFilter.replaceChildren(...options);
  }
  productFilter.value = selected;
}

function renderYears(years, selectedYear, activeYear) {
  followYear.setAttribute("aria-pressed", String(pinned === null));
  for (const item of years) {
    if (!yearCards.has(item.year)) {
      const button = element("button", null, "year-card");
      button.type = "button";
      const top = element("span", null, "year-card-top");
      const status = element("span", null, "row-state");
      const counts = element("span", null, "year-counts");
      const bar = element("progress");
      bar.setAttribute("aria-label", `${item.year} 年核验进度`);
      top.append(element("strong", item.year), status);
      button.append(top, bar, counts);
      button.addEventListener("click", () => selectTask({ group, year: item.year, part }));
      byId("year-grid").append(button);
      yearCards.set(item.year, { button, status, counts, bar });
    }
    const { button, status, counts, bar } = yearCards.get(item.year);
    const selected = item.year === selectedYear;
    const label = yearStates[item.state] || yearStates.unknown;
    button.dataset.selected = String(selected);
    button.setAttribute("aria-pressed", String(selected));
    button.setAttribute("aria-label", `${item.year} 年${item.year === activeYear ? "，当前任务" : ""}，${label}，已核验 ${item.verified}/${item.total} 次起报`);
    status.dataset.state = item.state;
    status.textContent = label;
    counts.textContent = `${number.format(item.verified)} / ${number.format(item.total)} 次起报`;
    bar.max = item.total;
    bar.value = item.verified;
  }
}

function renderBatches(batches) {
  const month = Number(monthFilter.value);
  const showCutover = cutover.startsWith(String(year)) && month === Number(cutover.slice(5, 7));
  byId("cutover-note").hidden = !showCutover;
  if (showCutover) {
    text("cutover-note", `IFS 于 ${cutover.replace("T", " ").slice(0, 16)} UTC 切换时效。切换当天的两次起报分别下单。`);
  }
  if (month) batches = batches.filter(batch => {
    const [start, end] = batch.batch.split("_").map(date => Number(date.slice(4, 6)));
    return start <= month && month <= end;
  });
  const signature = JSON.stringify(batches);
  if (signature === lastBatches) return;
  lastBatches = signature;
  const container = byId("recent-rows");
  const open = new Set([...container.querySelectorAll("details[open]")].map(row => row.dataset.batch));
  const rows = batches.map((batch) => {
    const row = element("details", null, "batch-row");
    row.dataset.batch = batch.batch;
    row.open = open.has(batch.batch);
    const summary = element("summary");
    const title = element("span", formatBatch(batch.batch), "batch-label");
    const status = element("span", null, "batch-status");
    const timing = batch.timing || {};
    status.append(stateBadge(batch.state));
    if (["verified", "transferring", "validation"].includes(batch.state)) {
      status.append(element("span", `${batch.progress}%`, "batch-elapsed"));
    }
    if (timing.total != null) {
      const label = timing.pickup_wait == null ? "总用时" : "目录＋接手后";
      const spent = element("span", duration(timing.total), "batch-elapsed");
      spent.title = label;
      spent.setAttribute("aria-label", `${label} ${duration(timing.total)}`);
      status.append(spent);
    }
    summary.append(title, status);
    const stats = [batchMeta(batch), batch.horizon == null ? null : `+${batch.horizon} h`, batch.speed_bytes_s == null ? null :
      `${batch.state === "verified" ? "平均 " : ""}${speed(batch.speed_bytes_s)}`,
      timing.per_cycle == null ? null : `${timing.per_cycle.toFixed(1)} 秒／起报`].filter(Boolean).join(" · ");
    row.append(summary, phaseTimings(timing, liveTimer[batch.state]), element("p", stats, "batch-metrics"));
    return row;
  });
  container.replaceChildren(...(rows.length ? rows : [element("p", "暂无批次记录", "empty")]));
}

function render(data) {
  document.title = `${data.year} ${data.group_label} · 下载监控`;
  if (year !== data.year || group !== data.group || part !== data.part) monthFilter.value = "all";
  year = data.year;
  group = data.group;
  part = data.part;
  cutover = data.cutover || "";
  text("group-name", data.group_label);
  text("year", data.year);
  text("product-name", partNames[part] + (data.levels.length ? ` · ${data.levels.join("/")} hPa` : ""));
  text("years-heading", `${data.group_label}年度总览`);
  renderGroups(data);
  renderProducts(data.products, part);
  renderYears(data.years, data.year, data.active_year);
  text("updated", `${clock.format(new Date(data.updated))} CST`);
  byId("updated").dateTime = data.updated;
  text("percent", `${(100 * data.verified / data.total).toFixed(1)}%`);
  text("counts", `${number.format(data.verified)} / ${number.format(data.total)} 次起报`);
  byId("annual").max = data.total;
  byId("annual").value = data.verified;
  text("files", number.format(data.files));
  text("stored", bytes(data.bytes));
  text("free", bytes(data.free));

  const [phaseLabel, detail] = phases[data.state] || phases.unknown;
  const extra = data.partial
    ? `${data.partial.batch ? `${formatBatch(data.partial.batch)} UTC · ` : ""}已写入 ${bytes(data.partial.bytes)}`
    : data.error_log ? `错误日志 ${data.error_log}` : detail;
  byId("phase").dataset.state = data.state;
  text("phase-label", phaseLabel);
  text("phase-detail", extra);
  const cost = data.last_cost;
  text("last-batch", cost ? `${formatBatch(cost.batch)} UTC` : "—");
  text("last-counts", cost ? `${number.format(cost.number_of_fields)} 场 / ${cost.number_of_tapes} 带` : "—");
  text("last-latency", cost ? `${cost.list_s.toFixed(1)} 秒` : "—");
  const next = data.next_order;
  const nextState = { submitted: "已提交", queued: "排队中", active: "处理中", complete: "已就绪" };
  text("next-order", next ? `${formatBatch(next.batch)} · ${nextState[next.status] || "状态待更新"}` : "—");
  renderTransfer(data.transfer);

  const [north, west, south, east] = data.area;
  text("area", south === -90 && north === 90 ? "全球" : `${south}–${north}°N，${west}–${east}°E`);
  text("grid", `${data.grid}°`);
  text("cycles", `${data.cycles_utc.map((h) => `${String(h).padStart(2, "0")}:00`).join(" / ")} UTC`);
  text("horizons", `${data.horizons.join(" / ")} 小时`);
  text("cutover", data.cutover ? `${data.cutover.replace("T", " ").slice(0, 16)} UTC` : "—");
  text("parameters-label", data.supplemental ? "附加变量" : "变量");
  text("parameters", data.parameters.join(" · ") || "—");
  byId("field-references").hidden = !data.references?.length;
  if (data.references?.length) {
    text("reference-groups", data.references.map(source => `${source.label}（${source.count} 项）`).join("、"));
  }
  text("directory", data.directory);
  renderMonths(data.months);
  byId("annual-state").dataset.state = data.state;
  text("annual-state", statusLabel(data.state));
  allBatches = data.recent;
  renderBatches(allBatches);
}

let refreshTimer;
let requestId = 0;
async function refresh() {
  const id = ++requestId;
  clearTimeout(refreshTimer);
  byId("refresh").disabled = true;
  try {
    const query = pinned === null ? "" : `?${new URLSearchParams(pinned)}`;
    const response = await fetch(`/api/status${query}`, { signal: AbortSignal.timeout(8000) });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (id !== requestId) return;
    render(data);
    byId("connection").dataset.live = "true";
    text("connection-text", "实时更新");
    byId("offline").hidden = true;
  } catch {
    if (id !== requestId) return;
    byId("connection").dataset.live = "false";
    text("connection-text", "连接中断");
    byId("offline").hidden = false;
  } finally {
    if (id === requestId) {
      byId("refresh").disabled = false;
      refreshTimer = setTimeout(refresh, 5000);
    }
  }
}

function selectTask(selection) {
  pinned = selection;
  followYear.setAttribute("aria-pressed", String(pinned === null));
  refresh();
}

byId("refresh").addEventListener("click", refresh);
followYear.addEventListener("click", () => selectTask(null));
productFilter.addEventListener("change", () => selectTask({ group, year, part: productFilter.value }));
monthFilter.addEventListener("change", () => renderBatches(allBatches));
refresh();
