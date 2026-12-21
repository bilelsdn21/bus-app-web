import { useEffect, useMemo, useState } from "react";
import { api } from "../api.js";
import { fmtTND } from "../colors.js";

const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const frDate = (s) => (s ? `${s.slice(8, 10)}/${s.slice(5, 7)}/${s.slice(0, 4)}` : "—");
const MAX_DAYS = 1830;                                   // keep in step with the server (5 years)
const dayCount = (a, b) => Math.round((new Date(b + "T00:00:00") - new Date(a + "T00:00:00")) / 864e5) + 1;
const inp = "h-11 w-full rounded-xl border border-slate-300 px-3 text-sm outline-none focus:border-amber-400 focus:ring-2 focus:ring-amber-100";

function presets(year, month) {
  const n = new Date(), y = n.getFullYear(), m = n.getMonth();
  return [
    ["Mois affiché", iso(new Date(year, month - 1, 1)), iso(new Date(year, month, 0))],
    ["Mois dernier", iso(new Date(y, m - 1, 1)), iso(new Date(y, m, 0))],
    ["3 derniers mois", iso(new Date(y, m - 2, 1)), iso(new Date(y, m + 1, 0))],
    ["6 derniers mois", iso(new Date(y, m - 5, 1)), iso(new Date(y, m + 1, 0))],
    ["Cette année", iso(new Date(y, 0, 1)), iso(new Date(y, 11, 31))],
    ["Année dernière", iso(new Date(y - 1, 0, 1)), iso(new Date(y - 1, 11, 31))],
  ];
}

function Card({ r, grand }) {
  const pos = r.net >= 0;
  const sub = grand ? "text-sky-200" : "text-slate-400";
  return (
    <div className={`rounded-2xl p-4 shadow-lg ring-1 ${grand ? "bg-[#1a3a5c] text-white ring-[#1a3a5c]" : "bg-white ring-slate-200"}`}>
      <div className={`flex items-baseline justify-between text-xs font-bold uppercase tracking-wider ${sub}`}>
        <span>{r.region}</span><span className="text-[10px] normal-case">{r.count} véhicule{r.count > 1 ? "s" : ""}</span>
      </div>
      <div className="mt-2 flex items-end justify-between gap-2">
        <div>
          <div className={`text-[11px] ${sub}`}>Loyers</div>
          <div className="text-sm font-semibold">{fmtTND(r.loyer)}</div>
        </div>
        <div className="text-right">
          <div className={`text-[11px] ${sub}`}>Net</div>
          <div className={`text-lg font-extrabold ${grand ? (pos ? "text-emerald-300" : "text-rose-300") : (pos ? "text-emerald-600" : "text-rose-600")}`}>
            {fmtTND(r.net)} <span className="text-xs font-semibold">({r.pct})</span>
          </div>
        </div>
      </div>
      <div className={`mt-2 flex justify-between border-t pt-2 text-[11px] ${grand ? "border-white/15 text-sky-200" : "border-slate-100 text-slate-400"}`}>
        <span>Recettes {fmtTND(r.revenue)}</span><span>Carburant {fmtTND(r.fuel)}</span>
      </div>
    </div>
  );
}

// "The same figures as the monthly cards, over a period I choose."
export default function PeriodSummary({ year, month, onClose }) {
  const first = presets(year, month)[0];
  const [from, setFrom] = useState(first[1]);
  const [to, setTo] = useState(first[2]);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState("");

  const problem = useMemo(() => {
    if (!from || !to) return "Choisissez une date de début et une date de fin.";
    if (to < from) return "La date de fin est avant la date de début.";
    if (from < "2000-01-01" || to > "2100-12-31") return "Les dates doivent être comprises entre 2000 et 2100.";
    if (dayCount(from, to) > MAX_DAYS) return "Période trop longue (5 ans maximum).";
    return "";
  }, [from, to]);

  useEffect(() => {
    setErr("");
    if (problem) { setData(null); return; }
    let alive = true;
    setLoading(true);
    const t = setTimeout(() => {
      api.calendarPeriod(from, to)
        .then((r) => alive && setData(r))
        .catch((e) => alive && (setErr(e.message), setData(null)))
        .finally(() => alive && setLoading(false));
    }, 300);
    return () => { alive = false; clearTimeout(t); };
  }, [from, to, problem]);

  const days = !problem ? dayCount(from, to) : 0;
  return (
    <div className="space-y-4 rounded-2xl bg-white p-4 shadow-lg ring-2 ring-amber-300">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h2 className="text-base font-bold text-[#1a3a5c]">📆 Résultats sur une période de votre choix</h2>
          <p className="text-xs text-slate-400">Les mêmes chiffres que les cartes du mois, pour n'importe quelles dates.</p>
        </div>
        <button onClick={onClose} aria-label="Fermer" className="-m-2 p-2 text-lg text-slate-400 hover:text-slate-700">✕</button>
      </div>

      <div className="flex flex-wrap gap-1.5">
        {presets(year, month).map(([label, f, t]) => (
          <button key={label} onClick={() => { setFrom(f); setTo(t); }}
            className={`h-9 rounded-full px-3 text-xs font-semibold ${from === f && to === t ? "bg-[#1a3a5c] text-white" : "bg-slate-100 text-slate-600 hover:bg-slate-200"}`}>{label}</button>
        ))}
      </div>
      <div className="grid grid-cols-2 gap-3">
        <label className="block"><span className="mb-1 block text-xs font-semibold text-slate-500">Du</span>
          <input type="date" className={inp} value={from} min="2000-01-01" max="2100-12-31" onChange={(e) => setFrom(e.target.value)} /></label>
        <label className="block"><span className="mb-1 block text-xs font-semibold text-slate-500">Au</span>
          <input type="date" className={inp} value={to} min="2000-01-01" max="2100-12-31" onChange={(e) => setTo(e.target.value)} /></label>
      </div>
      {problem && <div className="rounded-lg bg-amber-50 px-3 py-2 text-xs font-semibold text-amber-700">{problem}</div>}
      {err && <div className="rounded-lg bg-rose-50 px-3 py-2 text-sm font-medium text-rose-700">{err}</div>}
      {!problem && <p className="text-xs text-slate-400">Du <b>{frDate(from)}</b> au <b>{frDate(to)}</b> — {days} jour{days > 1 ? "s" : ""}{loading ? " · calcul…" : ""}</p>}

      {data && !loading && data.empty && (
        <div className="rounded-xl bg-slate-50 p-6 text-center text-sm text-slate-500">
          🗓️ Aucun contrat ne couvre cette période : rien à calculer.
        </div>
      )}

      {data && !data.empty && <PeriodResults data={data} loading={loading} />}
    </div>
  );
}


export function PeriodResults({ data, loading }) {
  let block = null;
  return (
        <div className={loading ? "space-y-4 opacity-60 transition" : "space-y-4 transition"}>
          <div className="grid gap-3 sm:grid-cols-3">
            {data.regions.map((r) => <Card key={r.region} r={r} />)}
            <Card r={data.total} grand />
          </div>
          {data.estimated && (
            <p className="rounded-lg bg-amber-50 px-3 py-2 text-[11px] text-amber-700">
              <b className="uppercase">estimé</b> — le carburant de certains mois de cette période n'est pas encore définitif (montant réel non saisi) : le résultat sera ajusté quand il le sera.
            </p>
          )}

          <div className="overflow-x-auto rounded-xl ring-1 ring-slate-200">
            <table className="stack w-full text-sm">
              <thead><tr className="bg-slate-100 text-left text-xs text-slate-500">
                <th className="px-3 py-2">Véhicule</th><th>Jours</th><th className="text-right">Recettes</th>
                <th className="text-right">Loyer</th><th className="text-right">Carburant</th><th className="text-right">Net</th><th className="px-3 text-right">%</th>
              </tr></thead>
              <tbody>
                {data.buses.map((b) => {
                  const head = b.region !== block;
                  block = b.region;
                  return [
                    head && <tr key={`h-${b.region}`} className="region-row"><td colSpan={7} className="bg-sky-700 px-3 py-1 text-[11px] font-bold uppercase tracking-wider text-white">{b.region}</td></tr>,
                    <tr key={`${b.bus_id}-${b.region}`} className="border-t border-slate-100">
                      <td className="px-3 py-2 font-semibold text-slate-700"><span>{b.name}{b.partial && <span className="ml-1.5 rounded bg-amber-100 px-1 py-px text-[9px] font-bold uppercase text-amber-700" title="Seule une partie du contrat est dans la période : loyer et carburant au prorata des jours">part</span>}{b.is_estimated && <span className="ml-1 text-[9px] font-bold uppercase text-amber-500">est</span>}</span></td>
                      <td className="text-slate-500">{b.days}</td>
                      <td className="text-right">{fmtTND(b.revenue)}</td>
                      <td className="text-right text-slate-500">{fmtTND(b.loyer)}</td>
                      <td className="text-right text-slate-500">{fmtTND(b.fuel)}</td>
                      <td className={`text-right font-bold ${b.net >= 0 ? "text-emerald-600" : "text-rose-600"}`}>{fmtTND(b.net)}</td>
                      <td className={`px-3 text-right font-semibold ${b.net >= 0 ? "text-emerald-600" : "text-rose-600"}`}>{b.pct}</td>
                    </tr>,
                  ];
                })}
              </tbody>
            </table>
          </div>

          {data.rentals.total > 0 && (
            <div className="rounded-xl bg-amber-50 p-3 text-xs text-amber-800 ring-1 ring-amber-200">
              🚐 <b>Véhicules loués en renfort sur la période : − {fmtTND(data.rentals.total)}</b>
              <span className="text-amber-600"> (pour information, non déduit du net ci-dessus)</span>
              <div className="mt-1 flex flex-wrap gap-x-4">{data.rentals.by_region.map((r) => <span key={r.region}>{r.region} : {fmtTND(r.cost)}</span>)}</div>
            </div>
          )}

          <details className="text-[11px] text-slate-400">
            <summary className="cursor-pointer font-semibold text-slate-500">Comment ces chiffres sont calculés</summary>
            <ul className="mt-2 list-disc space-y-1 pl-5">
              <li><b>Recettes</b> : les sorties payantes dont la date est dans la période, comptées dans la région où se trouvait le véhicule ce jour-là.</li>
              <li><b>Loyer</b> : le loyer du contrat au prorata des jours de la période (jours dans la période ÷ jours du contrat).</li>
              <li><b>Carburant</b> : chaque mois (réel s'il est saisi, sinon estimé) au prorata des jours de la période dans ce mois.</li>
              <li><b>Net</b> = recettes − loyer − carburant. <b>%</b> = net ÷ loyer.</li>
              <li>Un mois entier donne les mêmes chiffres que la carte du calendrier tant que les contrats sont dans le mois ; si un contrat dépasse le mois, la carte du calendrier montre le résultat complet du contrat, alors que la période n'en compte que la part comprise dans les dates choisies.</li>
              <li>Une période coupée en deux donne, en additionnant les deux parties, exactement le même total.</li>
            </ul>
          </details>
        </div>
  );
}
