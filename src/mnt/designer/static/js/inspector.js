// Fetch the native report only when requested. A technology change needs only a new drawing.
function setupLayoutInspector(downloadLayout, canvasRevision) {
  const modal = document.getElementById("inspectorModal");
  const find = (selector) => modal.querySelector(selector);
  const picker = modal.querySelectorAll("[data-technology]");
  const image = find("#cell-preview");
  const viewport = find("#cell-viewport");
  const message = find("#cell-message");
  const svg = find("#cell-svg");
  const native = find("#cell-native");
  const status = find("#cell-export-status");
  const libraries = {
    qca: { name: "QCA ONE", format: "qca" },
    mol_qca: { name: "SIM(7)" },
    sidb: { name: "Bestagon", format: "sqd" },
  };
  let reportRequest, previewRequest, headers;
  let scale = 1;

  function rows(container, values) {
    container.replaceChildren();
    for (const [label, value] of Object.entries(values)) {
      const term = document.createElement("dt");
      const data = document.createElement("dd");
      term.textContent = label;
      data.textContent = value;
      container.append(term, data);
    }
  }

  function showReport(report) {
    rows(find("#layout-counts"), {
      Grid: report.hexagonal ? "Hexagonal" : "Cartesian",
      Dimensions: report.width + " × " + report.height,
      Clocking: report.clocking === "2DDWAVE" ? "2DDWave" : report.clocking,
      "Inputs / outputs": report.inputs + " / " + report.outputs,
      Wires: report.wires,
      Fanouts: report.fanouts,
      Crossings: report.crossings,
    });
    const timed = report.criticalPath !== null;
    rows(find("#layout-timing"), timed ? {
      "Critical path": report.criticalPath + " objects",
      "Cycles per result": report.cyclesPerResult,
    } : {});
    find("#timing-note").textContent = timed
      ? "The longest path includes wires and terminals."
      : "Complete the output paths and resolve design rule errors to see timing.";
    const mix = find("#gate-mix");
    mix.replaceChildren();
    const counts = Object.entries(report.gates).sort((a, b) => b[1] - a[1]);
    const total = counts.reduce((sum, [, count]) => sum + count, 0);
    find("#mix-title").textContent = "Logic gates (" + total + ")";
    for (const [label, count] of counts) {
      const row = document.createElement("div");
      const bar = document.createElement("span");
      bar.style.setProperty("--share", (100 * count / total) + "%");
      row.append(label, bar, String(count));
      mix.append(row);
    }
    find(".layout-report").hidden = false;
  }

  function disable(button, disabled) {
    // Bootstrap handles Escape inside the dialog. Disabling the focused button moves focus to the page.
    if (disabled && document.activeElement === button) modal.focus({ preventScroll: true });
    button.disabled = disabled;
  }

  function zoom(next) {
    const { clientWidth, clientHeight, scrollLeft, scrollTop } = viewport;
    const ratio = next / scale;
    scale = next;
    image.style.width = image.style.height = scale * 100 + "%";
    viewport.scrollLeft = (scrollLeft + clientWidth / 2) * ratio - clientWidth / 2;
    viewport.scrollTop = (scrollTop + clientHeight / 2) * ratio - clientHeight / 2;
    disable(find("#cell-in"), image.hidden || scale === 8);
    disable(find("#cell-out"), image.hidden || scale === 1);
    disable(find("#cell-fit"), image.hidden || scale === 1);
    find("#cell-fit").textContent = scale === 1 ? "Fit" : scale + "× · Fit";
  }
  find("#cell-out").onclick = () => zoom(scale / 2);
  find("#cell-in").onclick = () => zoom(scale * 2);
  find("#cell-fit").onclick = () => zoom(1);

  function clearPreview() {
    previewRequest?.abort();
    if (image.src) URL.revokeObjectURL(image.src);
    image.removeAttribute("src");
    svg.removeAttribute("href");
    find(".modal-footer").hidden = image.hidden = true;
    find("#cell-count").textContent = status.textContent = "";
    viewport.classList.remove("silicon");
    zoom(1);
  }

  async function preview(technology) {
    clearPreview();
    previewRequest = new AbortController();
    const { signal } = previewRequest;
    const { name, format } = libraries[technology];
    const route = "/export_" + technology + "_layout";
    for (const button of picker) button.setAttribute("aria-pressed", button.dataset.technology === technology);
    message.textContent = "Mapping cells with " + name + "…";
    try {
      const response = await fetch(route + "?preview=1", { signal, headers });
      if (response.headers.get("content-type")?.includes("application/json")) throw new Error((await response.json()).error);
      if (!response.ok) throw new Error("Could not load the cell layout.");
      const drawing = await response.blob();
      if (signal.aborted) return;
      // Use an image, never inline markup from an imported circuit.
      image.src = URL.createObjectURL(drawing);
      image.alt = name + " cell layout";
      await image.decode();
      if (signal.aborted) return;
      message.textContent = "";
      viewport.classList.toggle("silicon", technology === "sidb");
      image.hidden = false;
      zoom(1);
      const count = Number(response.headers.get("X-Cell-Count"));
      find("#cell-count").textContent = name + " · " + count.toLocaleString() + (technology === "sidb" ? " SiDBs" : " cells");
      svg.href = image.src;
      svg.download = "layout_" + technology + ".svg";
      find(".modal-footer").hidden = false;
      native.hidden = !format;
      if (format) {
        native.textContent = "Save ." + format;
        native.onclick = async () => {
          disable(native, true);
          try {
            await downloadLayout(route + "?format=" + format, "layout_" + technology + "." + format, { signal, headers });
          } catch (error) {
            if (!signal.aborted) status.textContent = error.message;
          } finally {
            native.disabled = false;
          }
        };
      }
    } catch (error) {
      if (!signal.aborted) message.textContent = error.message;
    }
  }

  for (const button of picker) button.onclick = () => preview(button.dataset.technology);
  modal.addEventListener("show.bs.modal", async () => {
    reportRequest = new AbortController();
    const { signal } = reportRequest;
    clearPreview();
    find(".layout-report").hidden = true;
    for (const button of picker) button.disabled = true;
    message.textContent = "Checking the layout…";
    try {
      headers = { "X-Layout-Revision": canvasRevision() };
      const report = await (await fetch("/layout_report", { signal, headers })).json();
      if (signal.aborted) return;
      if (!report.success) throw new Error(report.error);
      showReport(report);
      if (report.errors) {
        message.textContent = "Resolve design rule errors before previewing or exporting cells.";
        return;
      }
      for (const button of picker) {
        button.disabled = button.dataset.technology === "sidb"
          ? !report.hexagonal && report.clocking !== "2DDWAVE"
          : report.hexagonal;
      }
      const selected = find('[data-technology][aria-pressed="true"]:enabled') || find("[data-technology]:enabled");
      preview(selected.dataset.technology);
    } catch (error) {
      if (!signal.aborted) message.textContent = error.message;
    }
  });
  modal.addEventListener("hide.bs.modal", () => {
    reportRequest.abort();
    clearPreview();
  });
}
