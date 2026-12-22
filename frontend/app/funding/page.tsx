"use client";
import { api } from "@/lib/api";
import { useStore } from "@/lib/store";
import { Card, Metric, Loading, ErrorBox, PageHeader, Pill, fmtPct, useAgent, AiGate, ConfidenceMeter } from "@/components/ui";
import Gauge from "@/components/Gauge";
import { gradeColor } from "@/lib/chartTheme";

export default function FundingPage() {
  const { ref } = useStore();
  const r = ref();
  const fund = useAgent(() => api.funding(r), [JSON.stringify(r)], "funding");
  const invest = useAgent(() => api.strategy(r), [JSON.stringify(r)], "strategy", { enabled: false }); // AI recs, on View
  const d = fund.data?.data;
  const score = d?.investor_score ?? 0;
  // The strategy agent is an LLM; its JSON shape isn't guaranteed, so coerce to an
  // array before mapping — a non-array `recommendations` would otherwise crash the page.
  const recs = Array.isArray(invest.data?.data?.recommendations) ? invest.data.data.recommendations : [];

  return (
    <div>
      <PageHeader title="Funding Readiness" desc="Calibrated gradient boosting scores investability from real funding outcomes, adjusted by your traction." />
      {fund.error && <ErrorBox error={fund.error} />}
      {fund.loading ? <Loading /> : d && (
        <div className="grid lg:grid-cols-2 gap-4">
          <Card title="Investor score">
            <Gauge value={score} color={gradeColor(score)} unit="INVESTOR SCORE / 100" decimals={1} />
            <div className="text-center text-text-dim text-sm mt-3 flex items-center justify-center gap-2">
              Funding probability {fmtPct(d.funding_probability)} <Pill tone={d.trained ? "good" : "neutral"}>{d.trained ? "TRAINED" : "RULE-BASED"}</Pill>
            </div>
            {d.model_confidence != null && (
              <div className="mt-4">
                <ConfidenceMeter confidence={d.model_confidence} components={d.confidence_components} />
              </div>
            )}
          </Card>
          {invest.loading || !invest.data ? (
            <AiGate
              title="What investors want to see next"
              desc="An AI agent reads your numbers and suggests what to fix before you raise."
              loading={invest.loading}
              error={invest.error}
              onView={invest.refetch}
            />
          ) : (
          <Card title="What investors want to see next">
            {recs.length === 0 ? (
              <div className="text-text-dim text-sm">No recommendations available.</div>
            ) : (
              <ul className="space-y-2">
                {recs.map((rec: any, i: number) => (
                  <li key={i} className="flex items-start gap-2 text-sm">
                    <Pill tone={rec.priority === "high" ? "bad" : rec.priority === "medium" ? "warn" : "neutral"}>{rec.priority}</Pill>
                    <span><span className="text-accent">{rec.area}</span> — {rec.action}</span>
                  </li>
                ))}
              </ul>
            )}
          </Card>
          )}
        </div>
      )}
    </div>
  );
}
