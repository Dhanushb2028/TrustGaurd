/**
 * Data import page — admin only.
 *
 * Lets an admin upload a Kaggle fraud dataset (Sparkov or PaySim), configure a
 * sandbox institution name, and watch the import pipeline run. When the job
 * finishes it shows rows loaded/rejected, sandbox sign-in details, and benchmark
 * tables in the same layout as docs/phase-reports/own-models.md.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError, getToken } from "../api";
import { Badge, Button, Card, Empty, ErrorNote, PageHeader, Spinner, Table, td, th } from "../components/ui";
import { useSession } from "../App";

// ---- types -----------------------------------------------------------------

interface UploadResult {
  upload_id: string;
  format: "sparkov" | "paysim";
  row_estimate: number;
  date_range: { start: string; end: string };
  file_bytes: number;
}

interface SandboxUser { email: string; role: string }

interface BenchMetrics {
  rules?: number;
  score_ge_50?: { precision?: number; recall?: number; alerts_per_day?: number; fraud_dollars_caught?: number };
  any_rule_fires?: { precision?: number; recall?: number; alerts_per_day?: number };
  ranking_average_precision?: number;
  seconds?: number;
  skipped?: string;
  error?: string;
}

interface RuleBench {
  original_miner?: BenchMetrics;
  rule_intelligence?: BenchMetrics;
  training_window?: { start: string; end: string };
  holdout_window?: { start: string; end: string };
  skipped?: string;
  error?: string;
}

interface SentinelBench {
  heuristic_stand_in?: {
    likely_fraud_precision?: number; likely_fraud_fraud_cases?: number;
    likely_legit_fraud_cases?: number; likely_legit_share?: number; fraud_total?: number;
  };
  sentinel?: {
    likely_fraud_precision?: number; likely_fraud_fraud_cases?: number;
    likely_legit_fraud_cases?: number; likely_legit_share?: number; fraud_total?: number;
    seconds_to_train?: number; full_holdout?: { average_precision?: number; roc_auc?: number };
  };
  holdout_window?: { start: string; end: string };
  skipped?: string;
  error?: string;
}

interface ImportJob {
  job_id: string;
  format: string;
  status: "running" | "done" | "failed";
  stage: string;
  sandbox_name: string;
  rows_accepted: number;
  rows_rejected: number;
  members_loaded: number;
  sandbox_slug: string | null;
  sandbox_tenant_id: string | null;
  sandbox_users: SandboxUser[];
  benchmark: { rule_engines?: RuleBench; second_opinion?: SentinelBench };
  error: string | null;
  created_at: string;
  updated_at: string;
}

// ---- helpers ---------------------------------------------------------------

const fmt = (n: number | undefined | null) =>
  n == null ? "—" : n.toLocaleString(undefined, { maximumFractionDigits: 4 });

const pct = (n: number | undefined | null) =>
  n == null ? "—" : (n * 100).toFixed(1) + "%";

const fmtBytes = (n: number) => {
  if (n >= 1e9) return (n / 1e9).toFixed(1) + " GB";
  if (n >= 1e6) return (n / 1e6).toFixed(1) + " MB";
  return (n / 1e3).toFixed(0) + " KB";
};

const STAGE_LABELS: Record<string, string> = {
  starting: "Starting…", creating_tenant: "Creating sandbox institution…",
  converting: "Collecting member profiles…", loading: "Loading transactions…",
  features: "Rebuilding features…", rules: "Generating rule proposals…",
  model: "Training Sentinel candidate…", benchmark: "Running benchmarks…",
  done: "Complete", failed: "Failed",
};

const FORMAT_LABELS: Record<string, string> = {
  sparkov: "Sparkov – Credit Card Transactions",
  paysim: "PaySim – Mobile Money",
};

// ---- upload via XHR (needed for progress events) ---------------------------

function uploadFile(
  file: File,
  onProgress: (pct: number) => void,
): Promise<UploadResult> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/api/import/uploads?filename=${encodeURIComponent(file.name)}`);
    const token = getToken();
    if (token) xhr.setRequestHeader("Authorization", `Bearer ${token}`);
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) onProgress(Math.round((e.loaded / e.total) * 100));
    };
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(JSON.parse(xhr.responseText) as UploadResult);
      } else {
        let msg = xhr.statusText;
        try { const j = JSON.parse(xhr.responseText); msg = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail ?? j); }
        catch { /* ignore */ }
        reject(new ApiError(xhr.status, msg));
      }
    };
    xhr.onerror = () => reject(new ApiError(0, "Network error during upload."));
    xhr.send(file);
  });
}

// ---- sub-components --------------------------------------------------------

function ProgressBar({ value, label }: { value: number; label?: string }) {
  return (
    <div role="progressbar" aria-valuenow={value} aria-valuemin={0} aria-valuemax={100}
         aria-label={label ?? "Progress"} className="w-full">
      <div className="h-2 bg-slate-100 rounded-full overflow-hidden">
        <div className="h-full bg-teal transition-all duration-300 rounded-full"
             style={{ width: `${value}%` }} />
      </div>
      {label && <div className="text-xs text-slate-500 mt-1">{label}</div>}
    </div>
  );
}

function StageBadge({ stage, status }: { stage: string; status: string }) {
  const tone = status === "done" ? "good" : status === "failed" ? "critical" : "info";
  return <Badge tone={tone}>{STAGE_LABELS[stage] ?? stage}</Badge>;
}

function RuleBenchTable({ bench }: { bench: RuleBench }) {
  if (bench.skipped) return <p className="text-sm text-slate-500 italic">{bench.skipped}</p>;
  if (bench.error) return <p className="text-sm text-rose-700">{bench.error}</p>;

  const rows = [
    { label: "Original miner", d: bench.original_miner },
    { label: "Rule Intelligence", d: bench.rule_intelligence },
  ];

  return (
    <Table>
      <thead>
        <tr>
          <th className={th}>Engine</th>
          <th className={th}>Rules</th>
          <th className={th}>score≥50 precision</th>
          <th className={th}>score≥50 recall</th>
          <th className={th}>alerts/day</th>
          <th className={th}>$ caught</th>
          <th className={th}>Avg precision</th>
          <th className={th}>Time (s)</th>
        </tr>
      </thead>
      <tbody>
        {rows.map(({ label, d }) => (
          <tr key={label}>
            <td className={td + " font-medium"}>{label}</td>
            <td className={td}>{d?.rules ?? "—"}</td>
            <td className={td}>{pct(d?.score_ge_50?.precision)}</td>
            <td className={td}>{pct(d?.score_ge_50?.recall)}</td>
            <td className={td}>{fmt(d?.score_ge_50?.alerts_per_day)}</td>
            <td className={td}>{d?.score_ge_50?.fraud_dollars_caught != null ? "$" + fmt(d.score_ge_50.fraud_dollars_caught) : "—"}</td>
            <td className={td}>{fmt(d?.ranking_average_precision)}</td>
            <td className={td}>{fmt(d?.seconds)}</td>
          </tr>
        ))}
      </tbody>
    </Table>
  );
}

function SentinelBenchTable({ bench }: { bench: SentinelBench }) {
  if (bench.skipped) return <p className="text-sm text-slate-500 italic">{bench.skipped}</p>;
  if (bench.error) return <p className="text-sm text-rose-700">{bench.error}</p>;

  const rows = [
    { label: "Heuristic stand-in", d: bench.heuristic_stand_in },
    { label: "TrustGuard Sentinel", d: bench.sentinel },
  ];

  return (
    <Table>
      <thead>
        <tr>
          <th className={th}>Model</th>
          <th className={th}>likely_fraud precision</th>
          <th className={th}>likely_fraud cases</th>
          <th className={th}>likely_legit fraud let through</th>
          <th className={th}>likely_legit share</th>
          <th className={th}>Total fraud</th>
        </tr>
      </thead>
      <tbody>
        {rows.map(({ label, d }) => (
          <tr key={label}>
            <td className={td + " font-medium"}>{label}</td>
            <td className={td}>{pct(d?.likely_fraud_precision)}</td>
            <td className={td}>{d?.likely_fraud_fraud_cases ?? "—"}</td>
            <td className={td}>{d?.likely_legit_fraud_cases ?? "—"}</td>
            <td className={td}>{pct(d?.likely_legit_share)}</td>
            <td className={td}>{d?.fraud_total ?? "—"}</td>
          </tr>
        ))}
      </tbody>
    </Table>
  );
}

function JobCard({ job }: { job: ImportJob }) {
  const done = job.status === "done";
  const failed = job.status === "failed";
  const rb = job.benchmark?.rule_engines;
  const sb = job.benchmark?.second_opinion;

  return (
    <Card title={
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-display font-semibold text-[15px] text-navy">{job.sandbox_name}</span>
        <Badge tone="neutral">{FORMAT_LABELS[job.format] ?? job.format}</Badge>
        <StageBadge stage={job.stage} status={job.status} />
      </div>
    }>
      <div className="space-y-5">
        {/* Running progress */}
        {job.status === "running" && (
          <ProgressBar value={_stageProgress(job.stage)} label={STAGE_LABELS[job.stage] ?? job.stage} />
        )}

        {/* Error */}
        {failed && job.error && (
          <div role="alert" className="rounded-lg bg-rose-50 border border-rose-200 text-rose-800 text-sm px-4 py-3">
            {job.error}
          </div>
        )}

        {/* Stats grid */}
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-sm">
          <div><span className="text-slate-500 block">Format</span><span className="font-medium">{FORMAT_LABELS[job.format] ?? job.format}</span></div>
          <div><span className="text-slate-500 block">Rows loaded</span><span className="font-medium">{job.rows_accepted.toLocaleString()}</span></div>
          <div><span className="text-slate-500 block">Rows rejected</span><span className={`font-medium ${job.rows_rejected > 0 ? "text-amber-700" : ""}`}>{job.rows_rejected.toLocaleString()}</span></div>
          <div><span className="text-slate-500 block">Members</span><span className="font-medium">{job.members_loaded.toLocaleString()}</span></div>
        </div>

        {/* Sandbox sign-in */}
        {done && job.sandbox_slug && (
          <div className="rounded-lg bg-cyan-50 border border-cyan-200 p-4 space-y-2">
            <p className="text-sm font-semibold text-cyan-900">Sandbox ready — sign in details</p>
            <p className="text-sm text-cyan-800">Institution slug: <code className="font-mono bg-white px-1 rounded">{job.sandbox_slug}</code></p>
            <div className="text-sm text-cyan-800 space-y-0.5">
              {job.sandbox_users.map((u) => (
                <div key={u.email}>
                  <code className="font-mono bg-white px-1 rounded">{u.email}</code>{" "}
                  <span className="text-cyan-600">({u.role.replace("_", " ")})</span>
                </div>
              ))}
            </div>
            <p className="text-xs text-cyan-700">Password: the one you entered when starting the import. Rules and the Sentinel model are <em>pending</em> — approve them in the new institution's console to activate.</p>
          </div>
        )}

        {/* Benchmark tables */}
        {done && rb && (
          <div className="space-y-3">
            <h3 className="font-display font-semibold text-sm text-navy">Rule engine benchmark — holdout window</h3>
            <RuleBenchTable bench={rb} />
          </div>
        )}
        {done && sb && (
          <div className="space-y-3">
            <h3 className="font-display font-semibold text-sm text-navy">Second-opinion benchmark — holdout window</h3>
            <SentinelBenchTable bench={sb} />
          </div>
        )}

        {/* Disclaimer */}
        {done && (
          <p className="text-xs text-slate-500 italic">
            Note: Kaggle datasets are simulated or anonymised synthetic data. These benchmark results are an independent
            test of TrustGuard's own models on a known dataset, not proof of real-world performance on live member transactions.
          </p>
        )}

        <p className="text-xs text-slate-400">Job ID: {job.job_id} · Last updated: {new Date(job.updated_at).toLocaleTimeString()}</p>
      </div>
    </Card>
  );
}

function _stageProgress(stage: string): number {
  const order = ["starting", "creating_tenant", "converting", "loading", "features", "rules", "model", "benchmark", "done"];
  const idx = order.indexOf(stage);
  return idx < 0 ? 10 : Math.round((idx / (order.length - 1)) * 100);
}

// ---- main page component ---------------------------------------------------

export default function DataImport() {
  const { me } = useSession();

  // Upload state
  const [file, setFile] = useState<File | null>(null);
  const [uploadPct, setUploadPct] = useState(0);
  const [uploading, setUploading] = useState(false);
  const [uploadResult, setUploadResult] = useState<UploadResult | null>(null);
  const [uploadError, setUploadError] = useState<unknown>(null);
  const dropRef = useRef<HTMLDivElement>(null);

  // Job config
  const [sandboxName, setSandboxName] = useState("");
  const [sandboxPassword, setSandboxPassword] = useState("");
  const [maxMonths, setMaxMonths] = useState<string>("");
  const [sampleCustomers, setSampleCustomers] = useState<string>("");
  const [runBenchmarks, setRunBenchmarks] = useState(true);
  const [startError, setStartError] = useState<unknown>(null);
  const [starting, setStarting] = useState(false);

  // Jobs list
  const [jobs, setJobs] = useState<ImportJob[]>([]);
  const [jobsError, setJobsError] = useState<unknown>(null);

  // Restrict to admin role
  if (me.user.role !== "admin") {
    return (
      <div>
        <PageHeader title="Data import" />
        <p className="text-sm text-slate-600">Only administrators can import datasets.</p>
      </div>
    );
  }

  // Poll job list while any job is running
  const hasRunning = jobs.some((j) => j.status === "running");
  useEffect(() => {
    const load = async () => {
      try {
        const r = await api.get<{ jobs: ImportJob[] }>("/api/import/jobs");
        setJobs(r.jobs);
      } catch (e) {
        setJobsError(e);
      }
    };
    load();
    if (!hasRunning) return;
    const t = setInterval(load, 3000);
    return () => clearInterval(t);
  }, [hasRunning]);

  // Drag-and-drop handlers
  const onDragOver = useCallback((e: React.DragEvent) => { e.preventDefault(); }, []);
  const onDrop = useCallback((e: React.DragEvent) => {
    e.preventDefault();
    const f = e.dataTransfer.files[0];
    if (f) { setFile(f); setUploadResult(null); setUploadError(null); setUploadPct(0); }
  }, []);

  const onFileChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0] ?? null;
    setFile(f);
    setUploadResult(null);
    setUploadError(null);
    setUploadPct(0);
  };

  const handleUpload = async () => {
    if (!file) return;
    setUploading(true);
    setUploadError(null);
    setUploadPct(0);
    try {
      const r = await uploadFile(file, setUploadPct);
      setUploadResult(r);
      setUploadPct(100);
    } catch (e) {
      setUploadError(e);
    } finally {
      setUploading(false);
    }
  };

  const handleStart = async () => {
    if (!uploadResult) return;
    setStartError(null);
    setStarting(true);
    try {
      await api.post("/api/import/jobs", {
        upload_id: uploadResult.upload_id,
        sandbox_name: sandboxName,
        sandbox_password: sandboxPassword,
        max_months: maxMonths ? parseInt(maxMonths, 10) : null,
        sample_customers: sampleCustomers ? parseInt(sampleCustomers, 10) : null,
        run_benchmarks: runBenchmarks,
      });
      // Reload jobs
      const r = await api.get<{ jobs: ImportJob[] }>("/api/import/jobs");
      setJobs(r.jobs);
      // Reset upload form
      setFile(null);
      setUploadResult(null);
      setUploadPct(0);
      setSandboxName("");
      setSandboxPassword("");
      setMaxMonths("");
      setSampleCustomers("");
    } catch (e) {
      setStartError(e);
    } finally {
      setStarting(false);
    }
  };

  const isPaySim = uploadResult?.format === "paysim";
  const canStart = uploadResult && sandboxName.length >= 2 && sandboxPassword.length >= 10;

  return (
    <div className="space-y-6">
      <PageHeader
        title="Data import"
        sub="Upload a Kaggle fraud dataset to create a sandbox institution and test TrustGuard's own models on it."
      />

      {/* Upload card */}
      <Card title="Upload dataset">
        <div className="space-y-5">
          {/* Drop zone */}
          <div
            ref={dropRef}
            onDragOver={onDragOver}
            onDrop={onDrop}
            role="region"
            aria-label="File drop zone"
            className="border-2 border-dashed border-slate-300 rounded-xl p-8 text-center hover:border-teal transition-colors"
          >
            <div className="text-slate-500 text-sm mb-3">
              {file ? (
                <span className="font-medium text-navy">{file.name} ({fmtBytes(file.size)})</span>
              ) : (
                <>Drag and drop a <code>.csv</code> or <code>.zip</code> here, or</>
              )}
            </div>
            <label className="cursor-pointer">
              <span className="inline-flex items-center justify-center gap-2 rounded-lg font-semibold transition px-4 py-2 text-sm min-h-[40px] bg-white text-slate-900 border border-slate-300 hover:bg-slate-50">
                Choose file
              </span>
              <input type="file" accept=".csv,.zip" className="sr-only" onChange={onFileChange}
                     aria-label="Select dataset file" />
            </label>
            <p className="text-xs text-slate-400 mt-2">
              Supported: Sparkov fraudTrain.csv / fraudTest.csv · PaySim .csv · .zip containing one of the above
            </p>
          </div>

          {/* Upload progress */}
          {uploading && <ProgressBar value={uploadPct} label={`Uploading… ${uploadPct}%`} />}
          {!!uploadError && <ErrorNote error={uploadError} />}

          {/* Upload result */}
          {uploadResult && !uploading && (
            <div className="rounded-lg bg-emerald-50 border border-emerald-200 p-4 space-y-1 text-sm">
              <p className="font-semibold text-emerald-800">Upload complete</p>
              <p className="text-emerald-700">Format: <strong>{FORMAT_LABELS[uploadResult.format] ?? uploadResult.format}</strong></p>
              <p className="text-emerald-700">Rows (estimate): <strong>{uploadResult.row_estimate.toLocaleString()}</strong></p>
              {uploadResult.date_range.start && (
                <p className="text-emerald-700">
                  Date range: <strong>{uploadResult.date_range.start.slice(0, 10)}</strong>
                  {" "}&mdash;{" "}
                  <strong>{uploadResult.date_range.end.slice(0, 10)}</strong>
                </p>
              )}
            </div>
          )}

          {!uploading && file && !uploadResult && (
            <Button variant="primary" onClick={handleUpload}>Upload</Button>
          )}
        </div>
      </Card>

      {/* Job config card — shown only after a successful upload */}
      {uploadResult && (
        <Card title="Configure sandbox">
          <div className="space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <div>
                <label htmlFor="sb-name" className="block text-sm font-medium text-slate-700 mb-1">
                  Sandbox institution name <span aria-hidden>*</span>
                </label>
                <input
                  id="sb-name" type="text" value={sandboxName} onChange={(e) => setSandboxName(e.target.value)}
                  placeholder="Acme FCU – Kaggle test"
                  className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-teal"
                  aria-required="true"
                />
              </div>
              <div>
                <label htmlFor="sb-pass" className="block text-sm font-medium text-slate-700 mb-1">
                  Console user password <span aria-hidden>*</span>
                </label>
                <input
                  id="sb-pass" type="password" value={sandboxPassword} onChange={(e) => setSandboxPassword(e.target.value)}
                  placeholder="at least 10 characters"
                  className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-teal"
                  aria-required="true"
                />
                <p className="text-xs text-slate-400 mt-1">Used for all four sandbox roles: admin, senior analyst, analyst, auditor.</p>
              </div>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <div>
                <label htmlFor="max-months" className="block text-sm font-medium text-slate-700 mb-1">
                  Max months to import (optional)
                </label>
                <input
                  id="max-months" type="number" min="1" max="120" value={maxMonths}
                  onChange={(e) => setMaxMonths(e.target.value)}
                  placeholder="All available"
                  className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-teal"
                />
                <p className="text-xs text-slate-400 mt-1">Most recent N months of the date range.</p>
              </div>
              {isPaySim && (
                <div>
                  <label htmlFor="sample-cust" className="block text-sm font-medium text-slate-700 mb-1">
                    Sample customers (PaySim)
                  </label>
                  <input
                    id="sample-cust" type="number" min="1000" value={sampleCustomers}
                    onChange={(e) => setSampleCustomers(e.target.value)}
                    placeholder="50 000 (default)"
                    className="w-full border border-slate-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-teal"
                  />
                  <p className="text-xs text-slate-400 mt-1">Default 50 000 customers ≈ manageable memory.</p>
                </div>
              )}
            </div>

            <label className="flex items-center gap-2 cursor-pointer select-none">
              <input type="checkbox" checked={runBenchmarks} onChange={(e) => setRunBenchmarks(e.target.checked)}
                     className="w-4 h-4 accent-teal" />
              <span className="text-sm text-slate-700">Run rule-engine and second-opinion benchmarks after loading</span>
            </label>

            {!!startError && <ErrorNote error={startError} />}

            <Button variant="primary" onClick={handleStart} disabled={!canStart || starting}>
              {starting ? "Starting…" : "Start import"}
            </Button>

            {!canStart && (
              <p className="text-xs text-slate-400">Fill in sandbox name (≥ 2 chars) and password (≥ 10 chars) to enable.</p>
            )}
          </div>
        </Card>
      )}

      {/* Jobs list */}
      <Card title="Import jobs" pad={false}>
        {!!jobsError && <div className="p-5"><ErrorNote error={jobsError} /></div>}
        {jobs.length === 0 && !jobsError
          ? <Empty>No import jobs yet. Upload a dataset above to get started.</Empty>
          : (
            <div className="divide-y divide-line">
              {[...jobs].reverse().map((job) => (
                <div key={job.job_id} className="p-5">
                  <JobCard job={job} />
                </div>
              ))}
            </div>
          )
        }
      </Card>

      {/* Running spinner overlay hint */}
      {hasRunning && (
        <div className="text-xs text-slate-400 text-center">
          <Spinner label="Import running" /> Refreshing every 3 seconds…
        </div>
      )}
    </div>
  );
}
