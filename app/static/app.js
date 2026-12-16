const state = {
  jobId: null,
  job: null,
  drawings: [],
  filtered: [],
  page: 1,
  pageSize: 50,
  selectedDrawingId: null,
  run: null,
  selectedSheet: 1,
  polling: null,
};

const $ = (selector) => document.querySelector(selector);
const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[char]));
const activeJob = (job) => ["queued", "processing"].includes(job.status);

async function request(url, options = {}) {
  const response = await fetch(url, options);
  const contentType = response.headers.get("content-type") || "";
  const body = contentType.includes("application/json") ? await response.json() : await response.text();
  if (!response.ok) {
    const detail = body && body.detail;
    const message = typeof detail === "string" ? detail : detail?.message
      || (Array.isArray(detail) ? detail.map((issue) => issue.msg).join(". ") : body);
    throw Object.assign(new Error(message || `Request failed (${response.status})`), { detail, status: response.status });
  }
  return body;
}

function showNotice(element, message, kind = "") {
  element.textContent = message;
  element.className = `notice${kind ? ` ${kind}` : ""}`;
}

function hideNotice(element) {
  element.classList.add("hidden");
}

async function refreshJobs(selectedId) {
  try {
    const jobs = await request("/api/jobs");
    const select = $("#job-select");
    $("#job-history").classList.toggle("hidden", !jobs.length);
    if (!jobs.length) return [];
    select.innerHTML = jobs.map((job) =>
      `<option value="${escapeHtml(job.id)}">${escapeHtml(job.name)} · ${escapeHtml(job.status)}</option>`).join("");
    select.value = selectedId || state.jobId || jobs[0].id;
    return jobs;
  } catch (error) {
    showNotice($("#notice"), error.message, "error");
    return [];
  }
}

function setJobPanel(job) {
  state.job = job;
  $("#job-panel").classList.remove("hidden");
  $("#job-name").textContent = job.name;
  $("#job-status").textContent = job.status.replaceAll("_", " ");
  $("#job-status").className = `status-pill ${job.status}`;
  const finished = !activeJob(job);
  const progress = $("#processing-progress");
  progress.classList.toggle("hidden", finished);
  if (job.total_files) progress.value = job.progress_percent;
  else progress.removeAttribute("value");
  $("#processing-label").textContent = finished
    ? `${job.processed_files} processed · ${job.failed_files} failed · ${job.unsupported_files} unsupported`
    : job.total_files && job.completed_files === job.total_files ? "Reading drawing metadata…"
      : job.total_files ? `${job.completed_files} of ${job.total_files} files complete · ${job.failed_files} failed` : "Preparing drawings…";
  const current = $("#current-file");
  const files = job.current_files || (job.current_file ? [job.current_file] : []);
  current.classList.toggle("hidden", !files.length);
  current.textContent = files.join("\n");
  $("#retry-button").classList.toggle("hidden", !finished || !job.failed_files);
  $("#delete-job-button").classList.toggle("hidden", !finished);
  $("#nest-button").disabled = !finished || !state.drawings.length;
  $("#nest-preview-button").disabled = !finished || !state.drawings.length;
  $("#drawing-area").classList.toggle("hidden", !finished || !job.total_files);
  $("#nesting").classList.toggle("hidden", !finished || !job.processed_files);
  if (job.error) showNotice($("#notice"), job.error, "error");
}

async function loadDrawings(jobId) {
  const first = await request(`/api/jobs/${jobId}/drawings?offset=0&limit=1000`);
  const all = first.items || [];
  for (let offset = first.items.length; offset < first.total; offset += 1000) {
    const next = await request(`/api/jobs/${jobId}/drawings?offset=${offset}&limit=1000`);
    all.push(...next.items);
  }
  if (state.jobId !== jobId) return;
  state.drawings = all;
  filterDrawings();
  $("#nest-button").disabled = !state.job.processed_files;
  $("#nest-preview-button").disabled = !state.job.processed_files;
  const firstReview = all.find((item) => ["Needs setup", "Needs outline review", "Closed outline missing"].includes(drawingStatus(item)));
  selectDrawing((firstReview || all[0])?.id);
}

async function openJob(jobId) {
  if (!jobId) return;
  clearTimeout(state.polling);
  state.jobId = jobId;
  state.job = null;
  state.drawings = [];
  state.selectedDrawingId = null;
  state.selectedSheet = 1;
  state.page = 1;
  state.run = null;
  $("#drawing-search").value = "";
  $("#job-panel").classList.add("hidden");
  $("#drawing-area").classList.add("hidden");
  $("#nesting").classList.add("hidden");
  $("#nesting-result").classList.add("hidden");
  $("#exports").classList.add("hidden");
  hideNotice($("#notice"));
  hideNotice($("#nest-notice"));
  $("#nest-errors").classList.add("hidden");
  await pollJob(jobId);
}

async function pollJob(jobId) {
  try {
    const job = await request(`/api/jobs/${jobId}`);
    if (state.jobId !== jobId) return;
    setJobPanel(job);
    if (activeJob(job)) {
      state.polling = setTimeout(() => pollJob(jobId), 1200);
      return;
    }
    if (job.total_files) await loadDrawings(jobId);
    if (job.processed_files && state.jobId === jobId) await loadLatestNesting(jobId);
    if (state.jobId === jobId) await refreshJobs();
  } catch (error) {
    if (state.jobId === jobId) showNotice($("#notice"), error.message, "error");
  }
}

function selectFile(file) {
  $("#upload-title").textContent = file?.name || "Choose or drop a ZIP file";
  $("#upload-subtitle").textContent = file ? `${(file.size / (1024 * 1024)).toFixed(1)} MB` : "";
  $("#upload-button").disabled = !file?.name.toLowerCase().endsWith(".zip");
}

function uploadArchive() {
  const file = $("#zip-file").files[0];
  if (!file) return;
  const progress = $("#upload-progress");
  $("#zip-file").disabled = true;
  $("#upload-progress-value").textContent = "0%";
  $("#upload-progress-fill").style.width = "0%";
  progress.classList.remove("hidden");
  hideNotice($("#notice"));
  $("#upload-button").disabled = true;
  const form = new FormData();
  form.append("file", file);
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/jobs");
  xhr.addEventListener("loadend", () => {
    progress.classList.add("hidden");
    $("#zip-file").disabled = false;
    selectFile($("#zip-file").files[0]);
  });
  xhr.upload.addEventListener("progress", (event) => {
    if (!event.lengthComputable) return;
    const percent = Math.round(event.loaded / event.total * 100);
    $("#upload-progress-value").textContent = `${percent}%`;
    $("#upload-progress-fill").style.width = `${percent}%`;
  });
  xhr.addEventListener("load", async () => {
    let body;
    try {
      body = JSON.parse(xhr.responseText || "{}");
    } catch {
      showNotice($("#notice"), xhr.responseText || "Upload returned an invalid response.", "error");
      return;
    }
    if (xhr.status < 200 || xhr.status >= 300) {
      showNotice($("#notice"), body.detail || "Upload failed.", "error");
      return;
    }
    $("#zip-file").value = "";
    await refreshJobs(body.id);
    await openJob(body.id);
  });
  xhr.addEventListener("error", () => {
    showNotice($("#notice"), "Network error while uploading the ZIP archive.", "error");
  });
  xhr.send(form);
}

function filterDrawings() {
  const search = $("#drawing-search").value.trim().toLowerCase();
  state.filtered = state.drawings.filter((drawing) => {
    const text = `${drawing.source_name} ${drawing.part_number || ""} ${drawing.component_name || ""} ${drawing.material || ""} ${drawingStatus(drawing)} ${drawingMissingFields(drawing).join(" ")}`.toLowerCase();
    return text.includes(search);
  });
  state.page = Math.min(state.page, Math.max(1, Math.ceil(state.filtered.length / state.pageSize)));
  renderDrawingRows();
}

function drawingMissingFields(item) {
  return [
    [item.material, "material"], [item.thickness_mm, "thickness"], [item.quantity, "quantity"],
    [item.scale_mm_per_unit, "scale"],
  ].filter(([value]) => !value).map(([, label]) => label);
}

function drawingStatus(item) {
  if (item.status === "failed") return "Failed";
  if (item.status === "unsupported") return "Unsupported";
  if (item.nesting_exclusion) return "Excluded from nesting";
  if (item.section_stock) return "Box or tube stock";
  if (item.reference_only) return "PDF reference";
  if (!item.has_closed_geometry) return "Closed outline missing";
  if (item.automatic_review && !item.review_confirmed) return "Ready · automatically checked";
  if (drawingMissingFields(item).length) return "Needs setup";
  if (item.requires_review) return "Needs outline review";
  return "Ready for nesting";
}

function renderDrawingRows() {
  const start = (state.page - 1) * state.pageSize;
  const pageItems = state.filtered.slice(start, start + state.pageSize);
  $("#drawing-rows").innerHTML = pageItems.map((item) => {
    const status = drawingStatus(item);
    const material = [item.material, item.thickness_mm ? `${item.thickness_mm} mm` : null].filter(Boolean).join(" · ");
    const missing = status === "Needs setup" ? drawingMissingFields(item).join(", ") : "";
    const stateText = missing ? `Missing ${missing}` : status;
    return `<tr class="${item.id === state.selectedDrawingId ? "selected" : ""}">
      <td><button type="button" class="source-button" data-id="${escapeHtml(item.id)}" aria-pressed="${item.id === state.selectedDrawingId}">${escapeHtml(item.source_name)}</button>
      <span class="source-status status-${["Needs setup", "Needs outline review", "Closed outline missing"].includes(status) ? "review" : escapeHtml(item.status)}">${stateText}</span></td>
      <td>${escapeHtml(material || "—")}</td><td>${escapeHtml(item.quantity ?? "—")}</td>
    </tr>`;
  }).join("");
  const pages = Math.max(1, Math.ceil(state.filtered.length / state.pageSize));
  $("#page-label").textContent = `${state.page} / ${pages}`;
  $("#prev-page").disabled = state.page <= 1;
  $("#next-page").disabled = state.page >= pages;
  $("#table-count").textContent = `${state.filtered.length.toLocaleString()} drawings`;
}

function selectDrawing(id) {
  const drawing = state.drawings.find((item) => item.id === id);
  if (!drawing) return;
  state.selectedDrawingId = id;
  renderDrawingRows();
  $("#preview-title").textContent = drawing.part_number || drawing.source_name;
  $("#preview-meta").textContent = drawing.length_mm && drawing.width_mm
    ? `${Number(drawing.length_mm).toFixed(2)} × ${Number(drawing.width_mm).toFixed(2)} mm`
    : drawing.has_closed_geometry && !drawing.scale_mm_per_unit ? "Physical dimensions need a verified scale." : "";
  const path = `/api/jobs/${encodeURIComponent(state.jobId)}/drawings/${encodeURIComponent(id)}`;
  $("#source-download").href = `${path}/source`;
  $("#source-download").classList.remove("hidden");
  const preview = $("#drawing-preview");
  if (drawing.preview_available) {
    preview.innerHTML = `<img alt="Extracted drawing outline" src="${path}/preview?${encodeURIComponent(drawing.updated_at || "")}">`;
  } else {
    preview.innerHTML = "<p>No outline preview is available.</p>";
  }
  const flags = (drawing.review_flags || []).filter((flag) =>
    !(drawing.scale_mm_per_unit && flag.startsWith("DXF drawing units are missing or unsupported;")));
  if (drawing.nesting_exclusion && !flags.includes(drawing.nesting_exclusion)) flags.push(drawing.nesting_exclusion);
  if (drawing.extraction_error) flags.unshift(drawing.extraction_error);
  $("#review-flags").innerHTML = flags.length
    ? `<ul>${flags.map((flag) => `<li>${escapeHtml(flag)}</li>`).join("")}</ul>` : "";
  const form = $("#review-form");
  form.classList.toggle("hidden", ["failed", "unsupported"].includes(drawing.status));
  for (const field of ["scale_mm_per_unit", "length_mm", "width_mm", "review_confirmed"]) {
    const input = form.elements[field];
    input.disabled = !drawing.has_closed_geometry;
    input.closest("label").classList.toggle("hidden", input.disabled);
  }
  for (const input of form.querySelectorAll("input")) {
    if (input.type === "checkbox") input.checked = Boolean(drawing[input.name]);
    else input.value = drawing[input.name] ?? "";
  }
  hideNotice($("#review-notice"));
}

async function saveDrawing(event) {
  event.preventDefault();
  const { jobId, selectedDrawingId: id } = state;
  const drawing = state.drawings.find((item) => item.id === id);
  const form = event.currentTarget;
  const data = {};
  for (const input of form.querySelectorAll("input")) {
    if (input.disabled) continue;
    let value = input.value.trim() || null;
    if (input.type === "checkbox") value = input.checked;
    if (input.type === "number" && value !== null) value = input.valueAsNumber;
    if (value !== drawing[input.name]) data[input.name] = value;
  }
  const notice = $("#review-notice");
  if (!Object.keys(data).length) {
    showNotice(notice, "Drawing details are up to date.");
    return;
  }
  const button = form.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    const updated = await request(`/api/jobs/${jobId}/drawings/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
    });
    if (state.jobId !== jobId) return;
    Object.assign(drawing, updated);
    if (state.run) showNotice($("#nest-notice"), "Drawing updated. Generate fresh sheets before exporting.");
    state.run = null;
    $("#nesting-result").classList.add("hidden");
    $("#exports").classList.add("hidden");
    $("#nest-errors").classList.add("hidden");
    filterDrawings();
    if (state.selectedDrawingId === id) {
      selectDrawing(id);
      showNotice(notice, "Drawing saved.");
    }
  } catch (error) {
    if (state.jobId === jobId && state.selectedDrawingId === id) showNotice(notice, error.message, "error");
  } finally {
    button.disabled = false;
  }
}

function updateStockInputs() {
  const width = $("#sheet-width").value;
  for (const [selector, show] of [["#custom-width", width === "custom"], ["#alternative-stock", width !== "auto"]]) {
    const label = $(selector);
    label.classList.toggle("hidden", !show);
    label.querySelector("input").disabled = !show;
  }
}

async function runNesting(event) {
  event.preventDefault();
  const jobId = state.jobId;
  const planning = event.submitter?.id === "nest-preview-button";
  if (planning) {
    const inputs = ["sheet_length_mm", "custom_width_mm", "spacing_mm", "kerf_mm", "sheet_margin_mm", "preview_dxf_scale"];
    for (const field of inputs) {
      if (!event.currentTarget.elements[field].reportValidity()) return;
    }
  }
  const nestForm = $("#nest-form");
  const form = new FormData(nestForm);
  function fieldError(name, message) {
    const input = nestForm.querySelector(`[name="${name}"]`);
    input.closest("details").open = true;
    input.focus();
    showNotice($("#nest-notice"), message, "error");
  }
  const freeRotation = form.has("free_rotation");
  const rotations = form.getAll("rotation").map(Number);
  const additional = (form.get("additional_angles") || "").trim().replace(/°/g, " ");
  rotations.push(...additional.split(/[,;\s]+/).filter(Boolean).map(Number));
  if (!rotations.length && freeRotation) rotations.push(0, 90, 180, 270);
  if (!rotations.length) {
    return fieldError("rotation", "Select at least one rotation angle or enable free rotation.");
  }
  if (rotations.some((angle) => !Number.isFinite(angle)) || rotations.length > 36) {
    return fieldError("additional_angles", "Use up to 36 numeric angles in total. Separate additional angles with commas, like 30, 45, 60.");
  }
  const width = form.get("sheet_width_mm");
  const stockSizes = width === "auto" ? [] : (form.get("alternative_sizes") || "").split(/[,;\n]+/).map((value) => value.trim()).filter(Boolean);
  const alternatives = stockSizes.map((value) => value.match(/^(\d+(?:\.\d+)?)\s*[x×]\s*(\d+(?:\.\d+)?)$/i));
  if (alternatives.length > 4 || alternatives.some((size) => !size || !Number(size[1]) || !Number(size[2]))) {
    return fieldError("alternative_sizes", "Enter up to four alternative sizes like 6300 × 1800, 6300 × 2000. Leave this field blank for a single stock size.");
  }
  const config = {
    sheet_length_mm: Number(form.get("sheet_length_mm")),
    sheet_width_mm: width === "auto" ? null : Number(width === "custom" ? form.get("custom_width_mm") : width),
    material: form.get("material") ? String(form.get("material")).trim() : null,
    thickness_mm: form.get("thickness_mm") ? Number(form.get("thickness_mm")) : null,
    spacing_mm: Number(form.get("spacing_mm")),
    spacing_by_thickness: true,
    kerf_mm: Number(form.get("kerf_mm")),
    sheet_margin_mm: Number(form.get("sheet_margin_mm")),
    rotations,
    free_rotation: freeRotation,
    compact_blocks: form.has("compact_blocks"),
    rotation_step_deg: Number(form.get("rotation_step_deg")) || 5,
    alternative_stock_sizes: alternatives.map((size) => ({
      sheet_length_mm: Number(size[1]), sheet_width_mm: Number(size[2]),
    })),
    all_groups: $("#all-groups").checked,
    series_only: $("#series-only").checked,
    main_part_number: String(form.get("main_part_number") || "").trim() || null,
    planning_preview: planning,
    preview_dxf_scale: planning ? Number(form.get("preview_dxf_scale")) : null,
  };
  if (planning) {
    config.material = null;
    config.thickness_mm = null;
  }
  const button = event.submitter || $("#nest-button");
  $("#nest-button").disabled = true;
  $("#nest-preview-button").disabled = true;
  button.textContent = "Nesting…";
  hideNotice($("#nest-notice"));
  $("#nest-errors").classList.add("hidden");
  try {
    const result = await request(`/api/jobs/${jobId}/nesting`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(config),
    });
    if (state.jobId !== jobId) return;
    state.run = result;
    state.selectedSheet = 1;
    renderNesting();
    $("#nesting-result").scrollIntoView({ block: "start" });
  } catch (error) {
    if (state.jobId === jobId) {
      showNotice($("#nest-notice"), error.message, "error");
      renderExclusions($("#nest-errors"), error.detail?.excluded || []);
    }
  } finally {
    const disabled = !state.job?.processed_files || activeJob(state.job);
    $("#nest-button").disabled = disabled;
    $("#nest-preview-button").disabled = disabled;
    button.textContent = planning ? "Preview DXF layout" : "Generate production sheets";
  }
}

async function loadLatestNesting(jobId) {
  try {
    const result = await request(`/api/jobs/${jobId}/nesting/latest`);
    if (state.jobId !== jobId) return;
    state.run = result;
    renderNesting();
  } catch (error) {
    if (state.jobId === jobId && error.status !== 404) {
      showNotice($("#nest-notice"), error.message, error.status === 409 ? "warning" : "error");
    }
  }
}

function svgPath(geometry, sheetWidth, contourPaths) {
  if (contourPaths?.length) {
    return contourPaths.map((path) => path.map(([kind, ...coords]) =>
      `${kind} ${coords.map((value, index) => index % 2 ? sheetWidth - value : value).join(" ")}`).join(" ") + " Z").join(" ");
  }
  return geometry.map((polygon) => [polygon.outer, ...(polygon.holes || [])].map((ring) => {
    if (!ring.length) return "";
    const first = `M ${ring[0][0]} ${sheetWidth - ring[0][1]}`;
    return `${first} ${ring.slice(1).map(([x, y]) => `L ${x} ${sheetWidth - y}`).join(" ")} Z`;
  }).join(" ")).join(" ");
}

function partBounds(geometry) {
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const polygon of geometry) {
    for (const [x, y] of polygon.outer) {
      minX = Math.min(minX, x);
      minY = Math.min(minY, y);
      maxX = Math.max(maxX, x);
      maxY = Math.max(maxY, y);
    }
  }
  return [minX, minY, maxX, maxY];
}

const areaLabel = (value) => `${Number(value).toLocaleString(undefined, { maximumFractionDigits: 2 })} mm²`;
const scrapLabel = (value) => `${Number(value).toLocaleString(undefined, { maximumFractionDigits: 2 })}%`;

function renderNestedParts(layout) {
  const grouped = new Map();
  for (const part of layout.parts) {
    const key = part.drawing_id || part.part_number;
    if (!grouped.has(key)) grouped.set(key, { part, quantity: 0 });
    grouped.get(key).quantity++;
  }
  const parts = [...grouped.values()].sort((a, b) =>
    String(a.part.part_number).localeCompare(String(b.part.part_number)));
  $("#nested-part-rows").innerHTML = parts.map(({ part, quantity }) => {
    const [left, bottom, right, top] = partBounds(part.geometry);
    const width = right - left;
    const height = top - bottom;
    const pad = Math.max(width, height) * .08;
    const label = escapeHtml(part.part_number || part.component_name || "Part");
    const view = width > 0 && height > 0
      ? `<svg class="nested-part-view" viewBox="${left - pad} ${-top - pad} ${width + 2 * pad} ${height + 2 * pad}" role="img" aria-label="Outline of ${label}"><path class="part-shape" d="${svgPath(part.geometry, 0, part.contour_paths)}" fill-rule="evenodd"></path></svg>`
      : "—";
    const m = part.metrics;
    const size = m ? `${m.length_mm.toFixed(2)} × ${m.breadth_mm.toFixed(2)}` : "—";
    const weight = m ? m.weight_kg.toFixed(3) : "—";
    const cut = m ? (m.cut_length_mm / 1000).toFixed(3) : "—";
    return `<tr><td>${view}</td><th scope="row">${label}</th><td>${escapeHtml(layout.thickness_mm)}</td><td>${size}</td><td>${quantity}</td><td>${weight}</td><td>${cut}</td></tr>`;
  }).join("");
}

function renderSheet(resetView = true) {
  const run = state.run;
  const layout = run.layouts.find((item) => item.sheet_number === state.selectedSheet);
  if (!layout) return;
  const svg = $("#nest-svg");
  const length = layout.sheet_length_mm;
  const width = layout.sheet_width_mm;
  if (resetView) fitSheet();
  const margin = (layout.sheet_margin_mm || 0) + (layout.kerf_mm || 0) / 2;
  const boundary = margin > 0
    ? `<rect class="cutting-boundary" x="${margin}" y="${margin}" width="${length - 2 * margin}" height="${width - 2 * margin}"></rect>` : "";
  // Derived from the parts' current outlines, so the box always covers every part (also after drags).
  let reqL = 0, reqW = 0;
  for (const part of layout.parts) {
    const [, , maxX, maxY] = partBounds(part.geometry);
    reqL = Math.max(reqL, maxX);
    reqW = Math.max(reqW, maxY);
  }
  const reqMargin = margin + (layout.geometry_tolerance_mm || 0);
  reqL = reqL ? Math.min(length, Math.ceil(reqL + reqMargin)) : 0;
  reqW = reqW ? Math.min(width, Math.ceil(reqW + reqMargin)) : 0;
  const required = reqL && reqW && (reqL < length - 1 || reqW < width - 1)
    ? `<rect class="req-box" x="0" y="${width - reqW}" width="${reqL}" height="${reqW}"></rect>`
      + `<text class="req-label" x="${reqL}" y="${width - reqW - 6}">REQ ${reqW} W × ${reqL} L</text>` : "";
  svg.innerHTML = `<rect class="sheet-outline" x="0" y="0" width="${length}" height="${width}"></rect>` + boundary + required + layout.parts.map((part) => {
    const path = svgPath(part.geometry, width, part.contour_paths);
    const [minX, minY, maxX, maxY] = partBounds(part.geometry);
    const x = (minX + maxX) / 2;
    const y = width - (minY + maxY) / 2;
    const label = escapeHtml(part.part_number || part.component_name || "Part");
    const text = maxX - minX >= label.length * 5 && maxY - minY >= 12
      ? `<text class="part-label" x="${x}" y="${y}">${label}</text>` : "";
    const dimensions = part.original_length_mm && part.original_width_mm
      ? ` · ${Number(part.original_length_mm).toFixed(2)} × ${Number(part.original_width_mm).toFixed(2)} mm · ${Number(Number(part.rotation).toFixed(2))}°` : "";
    return `<g class="part-group" data-instance="${escapeHtml(part.instance_id)}" data-x="${part.x_mm}" data-y="${part.y_mm}"><title>${label}${dimensions}</title><path class="part-shape" d="${path}" fill-rule="evenodd"></path>${text}</g>`;
  }).join("");
  $("#utilization-value").textContent = `${layout.utilization_percent}%`;
  $("#utilization-fill").style.width = `${Math.min(100, layout.utilization_percent)}%`;
  const sheetArea = length * width;
  $("#sheet-size").textContent = `${length} × ${width} mm`;
  $("#sheet-count").textContent = layout.placed_count;
  $("#sheet-area").textContent = areaLabel(layout.component_area_mm2 ?? sheetArea - layout.unused_area_mm2);
  $("#sheet-waste").textContent = areaLabel(layout.unused_area_mm2);
  $("#sheet-scrap").textContent = scrapLabel(layout.scrap_percent ?? layout.unused_area_mm2 / sheetArea * 100);
  renderNestedParts(layout);
}

function renderNesting() {
  if (!state.run?.layouts?.length) return;
  const result = state.run;
  const summary = result.summary;
  $("#nesting-result").classList.remove("hidden");
  const planning = result.status === "preview";
  $("#exports").classList.toggle("hidden", planning);
  $("#planning-note").classList.toggle("hidden", !planning);
  $("#sheet-preview-title").textContent = planning ? "Planning preview" : "Sheet preview";
  $(".drag-help").classList.toggle("hidden", planning);
  $("#summary-sheets").textContent = summary.sheet_count;
  $("#summary-parts").textContent = summary.placed_count;
  $("#summary-area").textContent = areaLabel(summary.component_area_mm2);
  $("#summary-waste").textContent = areaLabel(summary.unused_area_mm2);
  $("#summary-utilization").textContent = scrapLabel(summary.utilization_percent ?? 0);
  $("#summary-scrap").textContent = scrapLabel(summary.scrap_percent ?? 100 - summary.utilization_percent);
  $("#sheet-select").innerHTML = result.layouts.map((layout) =>
    `<option value="${layout.sheet_number}">Sheet ${layout.sheet_number} · ${escapeHtml(layout.thickness_mm)} mm · ${escapeHtml(layout.material)} · ${layout.sheet_length_mm} × ${layout.sheet_width_mm}</option>`).join("");
  $("#sheet-select").value = String(state.selectedSheet);
  if (!planning) {
    const exportBase = `/api/jobs/${state.jobId}/nesting/${result.id}`;
    $("#download-all").href = `${exportBase}/pdf`;
    $("#download-actual-size").href = `${exportBase}/pdf?actual_size=true`;
    $("#download-excel").href = `${exportBase}/xlsx`;
  }
  $("#sheet-downloads").innerHTML = planning ? "" : result.layouts.map((layout) =>
    `<a href="/api/jobs/${state.jobId}/nesting/${result.id}/sheets/${layout.sheet_number}/pdf" download><strong>Sheet ${layout.sheet_number} · ${escapeHtml(layout.thickness_mm)} mm · ${escapeHtml(layout.material)}</strong><span>${layout.sheet_length_mm} × ${layout.sheet_width_mm} mm · ${layout.placed_count} parts · ${layout.utilization_percent}% utilized</span><b>↓</b></a>`).join("");
  const coverage = $("#bom-coverage");
  coverage.classList.toggle("hidden", !summary.bom_parts);
  coverage.textContent = summary.bom_parts
    ? `Found drawings for ${summary.bom_parts - summary.bom_missing} of ${summary.bom_parts} BOM part numbers in ${summary.main_part_number}. ${summary.bom_missing} missing from the ZIP.`
    : "";
  if (summary.ungraded_sheets?.length) {
    coverage.textContent += ` Confirm the material grade before cutting sheets ${summary.ungraded_sheets.join(", ")}.`;
  }
  if (summary.bom_shortfalls?.length) {
    coverage.append(" Parts below BOM quantity (placed / required) ");
    for (const row of summary.bom_shortfalls) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "source-button";
      button.dataset.reviewDrawing = row.drawing_id;
      button.textContent = `${row.part} (${row.placed}/${row.quantity})`;
      coverage.append(button, " ");
    }
  }
  renderExclusions($("#excluded-list"), summary.excluded || []);
  const references = summary.references || [];
  $("#references").classList.toggle("hidden", !references.length);
  $("#references").innerHTML = `<summary>Reference drawings (${references.length})</summary><ul>${references.map((item) =>
    `<li>${escapeHtml(item.name)} · ${escapeHtml(item.reason)}</li>`).join("")}</ul>`;
  renderSheet();
}

function renderExclusions(element, excluded) {
  element.classList.toggle("hidden", !excluded.length);
  const byReason = new Map();
  for (const item of excluded) {
    if (!byReason.has(item.reason)) byReason.set(item.reason, []);
    byReason.get(item.reason).push(item);
  }
  element.innerHTML = `<strong>Excluded drawings (${excluded.length})</strong>` + [...byReason].map(([reason, names]) =>
    `<details><summary>${escapeHtml(reason)} (${names.length})</summary><ul>${names.map((item) =>
      item.drawing_id?.startsWith("bom:") ? `<li>${escapeHtml(item.name)}</li>` :
      `<li><button class="source-button" type="button" data-review-drawing="${escapeHtml(item.drawing_id)}">${escapeHtml(item.name)}</button></li>`).join("")}</ul></details>`).join("");
}

function zoomSheet(direction) {
  const svg = $("#nest-svg");
  const view = svg.viewBox.baseVal;
  if (!view.width || !view.height) return;
  const factor = direction > 0 ? 1 / 1.2 : 1.2;
  const width = view.width * factor;
  const height = view.height * factor;
  const centerX = view.x + view.width / 2;
  const centerY = view.y + view.height / 2;
  svg.setAttribute("viewBox", `${centerX - width / 2} ${centerY - height / 2} ${width} ${height}`);
}

function fitBounds(minX, minY, maxX, maxY) {
  const margin = Math.max(maxX - minX, maxY - minY) * 0.035;
  $("#nest-svg").setAttribute("viewBox",
    `${minX - margin} ${minY - margin} ${maxX - minX + margin * 2} ${maxY - minY + margin * 2}`);
}

function fitSheet() {
  const layout = state.run?.layouts.find((item) => item.sheet_number === state.selectedSheet);
  if (layout) fitBounds(0, 0, layout.sheet_length_mm, layout.sheet_width_mm);
}

function fitParts() {
  const layout = state.run?.layouts.find((item) => item.sheet_number === state.selectedSheet);
  if (!layout?.parts.length) return;
  const [minX, minY, maxX, maxY] = partBounds(layout.parts.flatMap((part) => part.geometry));
  fitBounds(minX, layout.sheet_width_mm - maxY, maxX, layout.sheet_width_mm - minY);
}

async function retryFailed() {
  const jobId = state.jobId;
  const button = $("#retry-button");
  button.disabled = true;
  try {
    await request(`/api/jobs/${jobId}/retry`, { method: "POST" });
    if (state.jobId === jobId) await openJob(jobId);
  } catch (error) {
    if (state.jobId === jobId) showNotice($("#notice"), error.message, "error");
  } finally {
    button.disabled = false;
  }
}

async function deleteJob() {
  if (!state.jobId || !window.confirm("Delete this job, its source ZIP, extracted records, and nesting PDFs? This cannot be undone.")) return;
  try {
    await request(`/api/jobs/${state.jobId}`, { method: "DELETE" });
    if (state.polling) clearTimeout(state.polling);
    state.polling = null;
    state.jobId = null;
    state.job = null;
    state.run = null;
    state.drawings = [];
    $("#job-panel").classList.add("hidden");
    $("#drawing-area").classList.add("hidden");
    $("#nesting").classList.add("hidden");
    $("#nesting-result").classList.add("hidden");
    $("#exports").classList.add("hidden");
    const jobs = await refreshJobs();
    if (jobs.length) await openJob(jobs[0].id);
    showNotice($("#notice"), "Job and stored files deleted.");
  } catch (error) {
    showNotice($("#notice"), error.message, "error");
  }
}

function pointInSvg(event, svg) {
  const point = svg.createSVGPoint();
  point.x = event.clientX;
  point.y = event.clientY;
  return point.matrixTransform(svg.getScreenCTM().inverse());
}

function startDrag(event) {
  if (state.run?.status === "preview") return;
  const group = event.target.closest("[data-instance]");
  if (!group || !state.run) return;
  const layout = state.run.layouts.find((item) => item.sheet_number === state.selectedSheet);
  if (!layout) return;
  const svg = $("#nest-svg");
  const start = pointInSvg(event, svg);
  const originalX = Number(group.dataset.x);
  const originalY = Number(group.dataset.y);
  const drag = { group, start, originalX, originalY, layout, svg };
  group.classList.add("dragging");
  group.setPointerCapture(event.pointerId);
  const move = (pointerEvent) => {
    const current = pointInSvg(pointerEvent, svg);
    const dx = current.x - start.x;
    const dy = current.y - start.y;
    group.setAttribute("transform", `translate(${dx} ${dy})`);
  };
  const finish = async (pointerEvent) => {
    group.removeEventListener("pointermove", move);
    group.removeEventListener("pointerup", finish);
    group.removeEventListener("pointercancel", cancel);
    group.classList.remove("dragging");
    const current = pointInSvg(pointerEvent, svg);
    const dx = current.x - start.x;
    const dy = current.y - start.y;
    const x = Math.max(0, originalX + dx);
    const y = Math.max(0, originalY - dy);
    try {
      const result = await request(`/api/jobs/${state.jobId}/nesting/${state.run.id}/move`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sheet_number: state.selectedSheet, instance_id: group.dataset.instance, x_mm: x, y_mm: y }),
      });
      state.run.layouts = result.layouts;
      state.run.summary = result.summary;
      renderSheet(false);
    } catch (error) {
      group.removeAttribute("transform");
      showNotice($("#nest-notice"), error.message, "error");
    }
  };
  const cancel = () => {
    group.removeAttribute("transform");
    group.classList.remove("dragging");
    group.removeEventListener("pointermove", move);
    group.removeEventListener("pointerup", finish);
    group.removeEventListener("pointercancel", cancel);
  };
  group.addEventListener("pointermove", move);
  group.addEventListener("pointerup", finish);
  group.addEventListener("pointercancel", cancel);
}

$("#zip-file").addEventListener("change", (event) => selectFile(event.target.files[0]));
$("#upload-button").addEventListener("click", uploadArchive);
$("#drawing-search").addEventListener("input", () => { state.page = 1; filterDrawings(); });
$("#drawing-rows").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-id]");
  if (!button) return;
  selectDrawing(button.dataset.id);
  if (window.matchMedia("(max-width: 850px)").matches) $("#preview-title").scrollIntoView({ block: "start" });
});
$("#review-form").addEventListener("submit", saveDrawing);
$("#prev-page").addEventListener("click", () => { state.page = Math.max(1, state.page - 1); renderDrawingRows(); });
$("#next-page").addEventListener("click", () => { state.page += 1; renderDrawingRows(); });
$("#nest-form").addEventListener("submit", runNesting);
$("#sheet-width").addEventListener("change", updateStockInputs);
updateStockInputs();
$("#bulk-fill-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const jobId = state.jobId;
  const form = new FormData(event.currentTarget);
  const body = { confirm_reviewed: form.get("confirm_reviewed") === "on" };
  const material = String(form.get("material") || "").trim();
  if (material) body.material = material;
  for (const key of ["thickness_mm", "quantity", "pdf_scale_mm_per_unit", "dxf_scale_mm_per_unit"]) {
    if (form.get(key)) body[key] = Number(form.get(key));
  }
  const button = event.submitter;
  button.disabled = true;
  try {
    const r = await request(`/api/jobs/${jobId}/bulk-fill`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (state.jobId !== jobId) return;
    await openJob(jobId);
    const parts = [`material ${r.material}`, `thickness ${r.thickness}`, `quantity ${r.quantity}`, `scale ${r.scale}`];
    let message = `Filled ${parts.join(", ")}.`;
    if (r.automatic) message += ` ${r.automatic} DXFs passed automatic checks.`;
    if (body.confirm_reviewed) message += ` ${r.confirmed} marked reviewed; ${r.still_incomplete} still missing details.`;
    if (r.skipped_excluded) message += ` ${r.skipped_excluded} excluded drawings skipped.`;
    showNotice($("#nest-notice"), message);
  } catch (error) {
    if (state.jobId === jobId) showNotice($("#nest-notice"), error.message, "error");
  } finally {
    button.disabled = false;
  }
});
$("#all-groups").addEventListener("change", (event) => {
  const grouped = event.target.checked;
  $("#manual-group").classList.toggle("hidden", grouped);
  $("#manual-group").querySelectorAll("input").forEach((input) => { input.disabled = grouped; });
});
$("#retry-button").addEventListener("click", retryFailed);
$("#delete-job-button").addEventListener("click", deleteJob);
$("#sheet-select").addEventListener("change", (event) => { state.selectedSheet = Number(event.target.value); renderSheet(); });
$("#fit-parts").addEventListener("click", fitParts);
for (const selector of ["#excluded-list", "#nest-errors", "#bom-coverage"]) {
  $(selector).addEventListener("click", (event) => {
    const drawing = event.target.closest("[data-review-drawing]");
    if (!drawing) return;
    selectDrawing(drawing.dataset.reviewDrawing);
    $("#drawing-area").scrollIntoView({ block: "start" });
  });
}
$("#zoom-in").addEventListener("click", () => zoomSheet(1));
$("#zoom-out").addEventListener("click", () => zoomSheet(-1));
$("#fit-sheet").addEventListener("click", fitSheet);
$("#nest-svg").addEventListener("pointerdown", startDrag);
$("#job-select").addEventListener("change", (event) => openJob(event.target.value));
$("#drop-area").addEventListener("dragover", (event) => { event.preventDefault(); event.currentTarget.classList.add("dragging"); });
$("#drop-area").addEventListener("dragleave", (event) => event.currentTarget.classList.remove("dragging"));
$("#drop-area").addEventListener("drop", (event) => {
  event.preventDefault();
  event.currentTarget.classList.remove("dragging");
  const file = event.dataTransfer.files[0];
  if (file && !$("#zip-file").disabled) {
    const transfer = new DataTransfer();
    transfer.items.add(file);
    $("#zip-file").files = transfer.files;
    selectFile(file);
  }
});

refreshJobs().then((jobs) => {
  if (jobs.length) openJob(jobs[0].id);
});


// Light / dark theme. The choice is remembered in this browser; without one the system setting is used.
(function () {
  const root = document.documentElement;
  const button = document.getElementById("theme-toggle");
  function apply(theme) {
    root.setAttribute("data-theme", theme);
    const dark = theme === "dark";
    document.getElementById("theme-icon").textContent = dark ? "\u2600" : "\u263E";
    document.getElementById("theme-label").textContent = dark ? "Light" : "Dark";
    button.setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", dark ? "#0e171c" : "#142d39");
  }
  apply(root.getAttribute("data-theme") === "dark" ? "dark" : "light");
  button.addEventListener("click", () => {
    const next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
    apply(next);
    try { localStorage.setItem("theme", next); } catch (e) { /* storage unavailable */ }
  });
})();
