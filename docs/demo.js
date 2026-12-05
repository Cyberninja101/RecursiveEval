(() => {
  "use strict";

  const byId = (id) => document.getElementById(id);
  const taskSelect = byId("demo-task");
  const workloadSelect = byId("demo-workload");
  const candidateSelect = byId("demo-candidate");
  const status = byId("demo-status");
  const command = byId("demo-command");
  const context = byId("demo-context");
  const copyButton = byId("demo-copy");
  const repo = "https://github.com/Cyberninja101/RecursiveEval/blob/main/";
  const taskLabels = {fanout: "Feed fan-out", multitenant: "Tenant scheduling"};
  const candidateLabels = {
    naive: "Naive", reference: "Reference", push_all: "Push to all",
    fcfs: "First come, first served", round_robin: "Round robin",
  };
  const variantLabels = {dev: "Standard", celeb_heavy: "Celebrity-heavy", heavy: "Heavy", burst: "Burst", flood: "Flood"};
  const number = new Intl.NumberFormat("en-US", {maximumFractionDigits: 1});
  const percent = new Intl.NumberFormat("en-US", {style: "percent", maximumFractionDigits: 1});

  function value(format, amount, suffix = "") {
    return Number.isFinite(amount) ? format.format(amount) + suffix : "—";
  }

  function verdict(passed) {
    return passed === true ? "Pass" : passed === false ? "Miss" : "—";
  }

  function showComparison(task, workload, candidate) {
    const baseline = workload.trials.find((row) => row.candidate === task.baseline);
    byId("demo-baseline-label").textContent = candidateLabels[baseline.candidate] || baseline.candidate;
    byId("demo-choice-label").textContent = candidateLabels[candidate.candidate] || candidate.candidate;
    const rows = [
      ["p99 latency", value(number, baseline.p99_ms, " ms"), value(number, candidate.p99_ms, " ms")],
      ["On-time goodput", value(number, baseline.goodput_tps, " req/s"), value(number, candidate.goodput_tps, " req/s")],
      ["Verifier gates", verdict(baseline.gate_passed), verdict(candidate.gate_passed)],
      ["Workload SLO", verdict(baseline.slo_met), verdict(candidate.slo_met)],
    ];
    if (candidate.quiet_target !== null) {
      rows.splice(2, 0, ["Worst quiet tenant", value(percent, baseline.quiet_compliance), value(percent, candidate.quiet_compliance)]);
    }
    const tbody = byId("demo-values");
    tbody.replaceChildren();
    for (const [label, ...cells] of rows) {
      const row = document.createElement("tr");
      const th = document.createElement("th");
      th.scope = "row";
      th.textContent = label;
      row.append(th);
      for (const text of cells) {
        const td = document.createElement("td");
        td.textContent = text;
        if (text === "Pass") td.className = "demo-pass";
        if (text === "Miss") td.className = "demo-miss";
        row.append(td);
      }
      tbody.append(row);
    }
    const note = candidate.quiet_target === null
      ? ""
      : " Overall p99 includes all requests. The quiet-tenant gate targets " +
        percent.format(candidate.quiet_target) + " on-time compliance.";
    context.textContent = "Recorded development trials · seed " + workload.seed + " · " +
      candidate.seconds + " s · tier " + candidate.tier + "." + note;
    command.textContent = "allocbench verify --task " + task.id + " --candidate " +
      candidate.candidate + " --variant " + workload.variant + " --seed " + workload.seed;
    byId("demo-baseline-source").href = repo + baseline.source;
    byId("demo-candidate-source").href = repo + candidate.source;
    copyButton.textContent = "Copy CLI command";
  }

  async function start() {
    const response = await fetch("./demo.json");
    if (!response.ok) throw new Error("Could not load recorded trials");
    const data = await response.json();
    if (data.schema !== "recursiveeval.recorded_demo/1" || !data.tasks.length) {
      throw new Error("Unexpected demo data");
    }
    const task = () => data.tasks[Number(taskSelect.value)];
    const workload = () => task().workloads[Number(workloadSelect.value)];
    function render() {
      showComparison(task(), workload(), workload().trials.find((row) => row.candidate === candidateSelect.value));
    }
    function loadCandidates() {
      const options = workload().trials.filter((row) => row.candidate !== task().baseline);
      candidateSelect.replaceChildren(...options.map((row) =>
        new Option(candidateLabels[row.candidate] || row.candidate, row.candidate)));
      if (options.some((row) => row.candidate === "reference")) candidateSelect.value = "reference";
      render();
    }
    function loadWorkloads() {
      workloadSelect.replaceChildren(...task().workloads.map((entry, index) =>
        new Option(variantLabels[entry.variant] || entry.variant, index)));
      loadCandidates();
    }
    taskSelect.replaceChildren(...data.tasks.map((entry, index) =>
      new Option(taskLabels[entry.workload] || entry.id, index)));
    taskSelect.addEventListener("change", loadWorkloads);
    workloadSelect.addEventListener("change", loadCandidates);
    candidateSelect.addEventListener("change", render);
    copyButton.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(command.textContent);
        copyButton.textContent = "Copied";
      } catch {
        copyButton.textContent = "Select and copy the command";
      }
    });
    loadWorkloads();
    status.textContent = "";
    byId("demo-content").hidden = false;
  }

  start().catch(() => {
    status.textContent = "The demo data could not load. Refresh the page to try again.";
  });
})();
