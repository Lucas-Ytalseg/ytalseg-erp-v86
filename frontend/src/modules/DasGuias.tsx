import React, { useEffect, useMemo, useRef, useState } from "react";
import { abrirArquivoAutenticado, baixarArquivoAutenticado, obterSessaoAtual } from "../services/auth";

/**
 * V18 — Guias DAS (Simples Nacional).
 * Fonte de verdade (backend, main.py, bloco "V18: GUIAS DAS"):
 * - GET /das -> guias: id, competenciaMes, competenciaAno, vencimento (ISO), numeroDocumento,
 *   valor, status ("em_aberto" | "pago"), dataPagamento (ISO ou ""), valorPago, observacao, temArquivo.
 * - POST /das/upload (multipart files) -> itens gravados, erros, manuais (PDF que não deu pra ler).
 * - POST /das/manual, DELETE /das/manual/{token} -> completar/descartar um PDF pendente.
 * - PATCH /das/{id} -> status, dataPagamento, valorPago, observacao (e correções de competência/valor).
 * - GET /das/{id}/arquivo -> PDF (autenticado).
 * "Vencido" nunca é gravado: é calculado (em aberto e vencimento < hoje).
 */

const API_BASE = "/api";
const NOMES_MESES = ["", "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho", "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro"];
const ABREV = ["", "Jan", "Fev", "Mar", "Abr", "Mai", "Jun", "Jul", "Ago", "Set", "Out", "Nov", "Dez"];

type Guia = {
  id: string;
  competenciaMes: number | null;
  competenciaAno: number | null;
  vencimento: string;
  numeroDocumento: string;
  valor: number;
  status: "em_aberto" | "pago";
  dataPagamento: string;
  valorPago: number | null;
  observacao: string;
  temArquivo: boolean;
};

type Pendente = {
  token: string;
  arquivoNomeOriginal: string;
  faltando: string[];
  mensagem: string;
  competenciaMes: string;
  competenciaAno: string;
  vencimento: string;
  valor: string;
  numeroDocumento: string;
};

function hojeISO() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function brl(v: number) {
  return new Intl.NumberFormat("pt-BR", { style: "currency", currency: "BRL" }).format(Number(v || 0));
}

function curta(iso?: string) {
  if (!iso) return "-";
  const [a, m, d] = iso.split("-");
  if (!a || !m || !d) return iso;
  return `${d}/${m}/${a}`;
}

function situacao(g: Guia): "pago" | "vencido" | "aberto" {
  if (g.status === "pago") return "pago";
  if (g.vencimento && g.vencimento < hojeISO()) return "vencido";
  return "aberto";
}

function valorEfetivo(g: Guia) {
  return g.valorPago != null && g.valorPago > 0 ? g.valorPago : g.valor;
}

async function erroHttp(res: Response, padrao: string): Promise<string> {
  if (res.status === 401) return "Sua sessão expirou. Faça login novamente.";
  if (res.status === 403) return "Seu perfil é só de visualização — apenas o admin pode alterar as guias.";
  const corpo = await res.json().catch(() => ({} as any));
  if (typeof corpo?.detail === "string") return corpo.detail;
  return corpo?.erro || padrao;
}

export default function DasGuias() {
  const [guias, setGuias] = useState<Guia[]>([]);
  const [carregando, setCarregando] = useState(false);
  const [enviando, setEnviando] = useState(false);
  const [msg, setMsg] = useState("");
  const [admin, setAdmin] = useState(false);
  const [ano, setAno] = useState<number>(new Date().getFullYear());
  const [pendentes, setPendentes] = useState<Pendente[]>([]);
  const [editandoId, setEditandoId] = useState<string | null>(null);
  const [dataPagEdit, setDataPagEdit] = useState("");
  const inputRef = useRef<HTMLInputElement | null>(null);

  async function carregar() {
    setCarregando(true);
    try {
      const res = await fetch(`${API_BASE}/das`);
      if (!res.ok) throw new Error(await erroHttp(res, "Não consegui carregar as guias."));
      const json = await res.json();
      setGuias(json.guias || []);
    } catch (e: any) {
      setMsg(e?.message || "Erro ao carregar.");
    } finally {
      setCarregando(false);
    }
  }

  useEffect(() => {
    carregar();
    obterSessaoAtual().then((s) => setAdmin(s?.perfil === "admin")).catch(() => setAdmin(false));
  }, []);

  const anos = useMemo(() => {
    const s = new Set<number>(guias.map((g) => g.competenciaAno || 0).filter(Boolean));
    s.add(new Date().getFullYear());
    return [...s].sort((a, b) => b - a);
  }, [guias]);

  const doAno = useMemo(
    () => guias.filter((g) => g.competenciaAno === ano).sort((a, b) => (a.competenciaMes || 0) - (b.competenciaMes || 0)),
    [guias, ano]
  );

  const resumo = useMemo(() => {
    const pagas = doAno.filter((g) => g.status === "pago");
    const abertas = doAno.filter((g) => g.status !== "pago");
    const totalPago = pagas.reduce((s, g) => s + valorEfetivo(g), 0);
    return {
      totalPago,
      totalAberto: abertas.reduce((s, g) => s + g.valor, 0),
      qtdAberto: abertas.length,
      vencidas: abertas.filter((g) => situacao(g) === "vencido").length,
      media: pagas.length ? totalPago / pagas.length : 0,
      qtd: doAno.length,
    };
  }, [doAno]);

  const porMes = useMemo(() => {
    const m: { mes: number; total: number; guias: Guia[] }[] = [];
    for (let i = 1; i <= 12; i++) {
      const gs = doAno.filter((g) => g.competenciaMes === i);
      m.push({ mes: i, total: gs.reduce((s, g) => s + valorEfetivo(g), 0), guias: gs });
    }
    return m;
  }, [doAno]);
  const maxMes = Math.max(1, ...porMes.map((m) => m.total));

  const porAno = useMemo(() => {
    const mapa = new Map<number, { total: number; pago: number; qtd: number }>();
    for (const g of guias) {
      const a = g.competenciaAno || 0;
      if (!a) continue;
      const cur = mapa.get(a) || { total: 0, pago: 0, qtd: 0 };
      cur.total += valorEfetivo(g);
      if (g.status === "pago") cur.pago += valorEfetivo(g);
      cur.qtd += 1;
      mapa.set(a, cur);
    }
    return [...mapa.entries()].sort((a, b) => b[0] - a[0]);
  }, [guias]);

  async function enviarArquivos(lista: FileList | null) {
    if (!lista || !lista.length) return;
    setEnviando(true);
    setMsg("");
    try {
      const form = new FormData();
      Array.from(lista).forEach((f) => form.append("files", f));
      const res = await fetch(`${API_BASE}/das/upload`, { method: "POST", body: form });
      if (!res.ok) throw new Error(await erroHttp(res, "Falha ao enviar os PDFs."));
      const json = await res.json();
      const novos: Pendente[] = (json.manuais || []).map((p: any) => ({
        token: p.token,
        arquivoNomeOriginal: p.arquivoNomeOriginal,
        faltando: p.faltando || [],
        mensagem: p.mensagem || "",
        competenciaMes: p.dados?.competenciaMes ? String(p.dados.competenciaMes) : "",
        competenciaAno: p.dados?.competenciaAno ? String(p.dados.competenciaAno) : "",
        vencimento: p.dados?.vencimento || "",
        valor: p.dados?.valor ? String(p.dados.valor) : "",
        numeroDocumento: p.dados?.numeroDocumento || "",
      }));
      setPendentes((ant) => [...ant, ...novos]);
      const partes = [`${(json.itens || []).length} guia(s) gravada(s)`];
      if ((json.erros || []).length) partes.push(`${json.erros.length} recusada(s): ${json.erros.map((e: any) => `${e.arquivo} — ${e.erro}`).join(" | ")}`);
      if (novos.length) partes.push(`${novos.length} aguardando preenchimento manual (abaixo)`);
      setMsg(partes.join(". ") + ".");
      await carregar();
    } catch (e: any) {
      setMsg(e?.message || "Erro no envio.");
    } finally {
      setEnviando(false);
      if (inputRef.current) inputRef.current.value = "";
    }
  }

  async function salvarPendente(p: Pendente) {
    const corpo = {
      token: p.token,
      competenciaMes: Number(p.competenciaMes),
      competenciaAno: Number(p.competenciaAno),
      vencimento: p.vencimento,
      valor: Number(String(p.valor).replace(/\./g, "").replace(",", ".")) || Number(p.valor) || 0,
      numeroDocumento: p.numeroDocumento,
    };
    const res = await fetch(`${API_BASE}/das/manual`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(corpo),
    });
    if (!res.ok) {
      setMsg(await erroHttp(res, "Não consegui salvar."));
      return;
    }
    setPendentes((ant) => ant.filter((x) => x.token !== p.token));
    setMsg("Guia gravada.");
    carregar();
  }

  async function descartarPendente(p: Pendente) {
    await fetch(`${API_BASE}/das/manual/${p.token}`, { method: "DELETE" });
    setPendentes((ant) => ant.filter((x) => x.token !== p.token));
  }

  async function atualizar(id: string, dados: Record<string, any>) {
    const res = await fetch(`${API_BASE}/das/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(dados),
    });
    if (!res.ok) {
      setMsg(await erroHttp(res, "Não consegui atualizar a guia."));
      return;
    }
    await carregar();
  }

  async function excluir(g: Guia) {
    if (!window.confirm(`Excluir o DAS de ${NOMES_MESES[g.competenciaMes || 0]}/${g.competenciaAno}? O PDF também será apagado.`)) return;
    const res = await fetch(`${API_BASE}/das/${g.id}`, { method: "DELETE" });
    if (!res.ok) {
      setMsg(await erroHttp(res, "Não consegui excluir."));
      return;
    }
    carregar();
  }

  async function verPdf(g: Guia) {
    try {
      await abrirArquivoAutenticado(`${API_BASE}/das/${g.id}/arquivo`);
    } catch (e: any) {
      setMsg(e?.message || "Não consegui abrir o PDF.");
    }
  }

  async function baixarPdf(g: Guia) {
    try {
      await baixarArquivoAutenticado(`${API_BASE}/das/${g.id}/arquivo?baixar=true`, `DAS ${String(g.competenciaMes).padStart(2, "0")}-${g.competenciaAno}.pdf`);
    } catch (e: any) {
      setMsg(e?.message || "Não consegui baixar o PDF.");
    }
  }

  return (
    <div className="das-page">
      <style>{`
        .das-page { display: grid; gap: 16px; }
        .das-head { display: flex; justify-content: space-between; gap: 14px; align-items: end; flex-wrap: wrap; }
        .das-title h2 { margin: 0; font-size: 22px; font-weight: 1000; color: #111827; }
        .das-title p { margin: 6px 0 0; color: #6b7280; font-weight: 800; font-size: 13px; }
        .das-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
        .das-input, .das-select { border: 1px solid #d1d5db; border-radius: 10px; padding: 9px 11px; font-size: 13px; font-weight: 800; background: white; }
        .das-btn { border: 0; border-radius: 10px; padding: 9px 12px; font-weight: 900; cursor: pointer; background: #e5e7eb; color: #111; font-size: 13px; }
        .das-btn-green { background: #00B050; color: white; }
        .das-btn-red { background: #fee2e2; color: #991b1b; }
        .das-btn[disabled] { opacity: .6; cursor: default; }
        .das-msg { background: #f0fdf4; border: 1px solid #bbf7d0; color: #14532d; padding: 10px 12px; border-radius: 12px; font-weight: 800; font-size: 13px; }
        .das-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; }
        .das-cardbox { background: white; border: 1px solid #e5e7eb; border-radius: 18px; padding: 14px 16px; box-shadow: 0 6px 16px rgba(0,0,0,.05); }
        .das-cardbox .t { font-size: 12px; font-weight: 900; color: #6b7280; text-transform: uppercase; }
        .das-cardbox .v { font-size: 22px; font-weight: 1000; color: #111827; margin-top: 4px; }
        .das-cardbox .d { font-size: 12px; font-weight: 800; color: #6b7280; margin-top: 2px; }
        .das-card { background: white; border: 1px solid #e5e7eb; border-radius: 22px; box-shadow: 0 10px 24px rgba(0,0,0,.06); overflow: auto; }
        .das-card h3 { margin: 14px 16px 6px; font-size: 15px; font-weight: 1000; }
        .das-table { width: 100%; border-collapse: collapse; font-size: 13px; }
        .das-table th { text-align: left; background: #f9fafb; padding: 10px 12px; border-bottom: 1px solid #e5e7eb; font-weight: 1000; color: #374151; white-space: nowrap; }
        .das-table td { padding: 10px 12px; border-bottom: 1px solid #f3f4f6; font-weight: 800; color: #111827; vertical-align: middle; }
        .das-table td.num, .das-table th.num { text-align: right; white-space: nowrap; }
        .das-table td .das-actions { flex-wrap: nowrap; gap: 5px; }
        .das-table td .das-btn { padding: 6px 9px; font-size: 12px; white-space: nowrap; }
        .das-doc { font-size: 12px; color: #6b7280; white-space: nowrap; }
        .das-pill { display: inline-block; padding: 4px 9px; border-radius: 999px; font-size: 12px; font-weight: 1000; }
        .das-pill.pago { background: #dcfce7; color: #166534; }
        .das-pill.aberto { background: #e0f2fe; color: #075985; }
        .das-pill.vencido { background: #fee2e2; color: #991b1b; }
        .das-bars { display: grid; grid-template-columns: repeat(12, 1fr); gap: 6px; align-items: end; height: 150px; padding: 8px 16px 0; }
        .das-bar { background: #00B050; border-radius: 6px 6px 0 0; min-height: 2px; }
        .das-bar.vazio { background: #e5e7eb; }
        .das-bar-lbl { display: grid; grid-template-columns: repeat(12, 1fr); gap: 6px; padding: 4px 16px 14px; font-size: 11px; font-weight: 900; color: #6b7280; text-align: center; }
        .das-pend { background: #fffbeb; border: 1px solid #fde68a; border-radius: 16px; padding: 12px 14px; display: grid; gap: 8px; }
        .das-pend-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 8px; }
        .das-pend label { font-size: 11px; font-weight: 900; color: #6b7280; display: grid; gap: 3px; }
      `}</style>

      <div className="das-head">
        <div className="das-title">
          <h2>Guias DAS — Simples Nacional</h2>
          <p>Todas as guias DAS enviadas pela contabilidade, com o total pago por mês e por ano.</p>
        </div>
        <div className="das-actions">
          <select className="das-select" value={ano} onChange={(e) => setAno(Number(e.target.value))}>
            {anos.map((a) => (
              <option key={a} value={a}>{a}</option>
            ))}
          </select>
          {admin && (
            <>
              <input ref={inputRef} type="file" accept="application/pdf" multiple style={{ display: "none" }} onChange={(e) => enviarArquivos(e.target.files)} />
              <button className="das-btn das-btn-green" disabled={enviando} onClick={() => inputRef.current?.click()}>
                {enviando ? "Enviando…" : "Subir DAS (PDF)"}
              </button>
            </>
          )}
          <button className="das-btn" onClick={carregar} disabled={carregando}>Atualizar</button>
        </div>
      </div>

      {msg && <div className="das-msg">{msg}</div>}

      {pendentes.map((p, idx) => (
        <div className="das-pend" key={p.token}>
          <div style={{ fontWeight: 1000 }}>{p.arquivoNomeOriginal} — {p.mensagem}</div>
          <div className="das-pend-grid">
            <label>Mês (1-12)<input className="das-input" value={p.competenciaMes} onChange={(e) => setPendentes((l) => l.map((x, i) => (i === idx ? { ...x, competenciaMes: e.target.value } : x)))} /></label>
            <label>Ano<input className="das-input" value={p.competenciaAno} onChange={(e) => setPendentes((l) => l.map((x, i) => (i === idx ? { ...x, competenciaAno: e.target.value } : x)))} /></label>
            <label>Vencimento<input className="das-input" type="date" value={p.vencimento} onChange={(e) => setPendentes((l) => l.map((x, i) => (i === idx ? { ...x, vencimento: e.target.value } : x)))} /></label>
            <label>Valor (R$)<input className="das-input" value={p.valor} onChange={(e) => setPendentes((l) => l.map((x, i) => (i === idx ? { ...x, valor: e.target.value } : x)))} /></label>
            <label>Nº documento<input className="das-input" value={p.numeroDocumento} onChange={(e) => setPendentes((l) => l.map((x, i) => (i === idx ? { ...x, numeroDocumento: e.target.value } : x)))} /></label>
          </div>
          <div className="das-actions">
            <button className="das-btn das-btn-green" onClick={() => salvarPendente(p)}>Salvar guia</button>
            <button className="das-btn" onClick={() => descartarPendente(p)}>Descartar</button>
          </div>
        </div>
      ))}

      <div className="das-cards">
        <div className="das-cardbox"><div className="t">Pago em {ano}</div><div className="v">{brl(resumo.totalPago)}</div><div className="d">{resumo.qtd} guia(s) no ano</div></div>
        <div className="das-cardbox"><div className="t">Em aberto</div><div className="v">{brl(resumo.totalAberto)}</div><div className="d">{resumo.qtdAberto} guia(s){resumo.vencidas ? ` • ${resumo.vencidas} vencida(s)` : ""}</div></div>
        <div className="das-cardbox"><div className="t">Média mensal paga</div><div className="v">{brl(resumo.media)}</div><div className="d">sobre as guias pagas</div></div>
      </div>

      <div className="das-card">
        <h3>DAS por mês de competência — {ano}</h3>
        <div className="das-bars">
          {porMes.map((m) => (
            <div key={m.mes} title={`${NOMES_MESES[m.mes]}: ${brl(m.total)}`} className={`das-bar ${m.total ? "" : "vazio"}`} style={{ height: `${Math.max(2, (m.total / maxMes) * 140)}px` }} />
          ))}
        </div>
        <div className="das-bar-lbl">{porMes.map((m) => <div key={m.mes}>{ABREV[m.mes]}</div>)}</div>
      </div>

      <div className="das-card">
        <table className="das-table">
          <thead>
            <tr>
              <th>Competência</th>
              <th>Vencimento</th>
              <th className="num">Valor</th>
              <th>Situação</th>
              <th>Pago em</th>
              <th>Nº documento</th>
              <th>Ações</th>
            </tr>
          </thead>
          <tbody>
            {doAno.length === 0 && (
              <tr><td colSpan={7} style={{ color: "#6b7280" }}>Nenhuma guia em {ano}.</td></tr>
            )}
            {doAno.map((g) => {
              const s = situacao(g);
              return (
                <tr key={g.id}>
                  <td>{NOMES_MESES[g.competenciaMes || 0]}/{g.competenciaAno}</td>
                  <td>{curta(g.vencimento)}</td>
                  <td className="num">{brl(g.valor)}</td>
                  <td><span className={`das-pill ${s}`}>{s === "pago" ? "Pago" : s === "vencido" ? "Vencido" : "Em aberto"}</span></td>
                  <td>
                    {editandoId === g.id ? (
                      <span className="das-actions">
                        <input className="das-input" type="date" value={dataPagEdit} onChange={(e) => setDataPagEdit(e.target.value)} />
                        <button className="das-btn das-btn-green" onClick={async () => { await atualizar(g.id, { status: "pago", dataPagamento: dataPagEdit }); setEditandoId(null); }}>OK</button>
                        <button className="das-btn" onClick={() => setEditandoId(null)}>×</button>
                      </span>
                    ) : (
                      curta(g.dataPagamento)
                    )}
                  </td>
                  <td className="das-doc">{g.numeroDocumento || "-"}</td>
                  <td>
                    <span className="das-actions">
                      {g.temArquivo && <button className="das-btn" onClick={() => verPdf(g)}>Ver PDF</button>}
                      {g.temArquivo && <button className="das-btn" onClick={() => baixarPdf(g)}>Baixar</button>}
                      {admin && g.status !== "pago" && (
                        <button className="das-btn das-btn-green" onClick={() => { setEditandoId(g.id); setDataPagEdit(g.dataPagamento || hojeISO()); }}>Marcar pago</button>
                      )}
                      {admin && g.status === "pago" && (
                        <>
                          <button className="das-btn" onClick={() => { setEditandoId(g.id); setDataPagEdit(g.dataPagamento || g.vencimento || hojeISO()); }}>Data pgto</button>
                          <button className="das-btn" onClick={() => atualizar(g.id, { status: "em_aberto", dataPagamento: "" })}>Desfazer</button>
                        </>
                      )}
                      {admin && <button className="das-btn das-btn-red" title="Excluir guia" onClick={() => excluir(g)}>🗑</button>}
                    </span>
                  </td>
                </tr>
              );
            })}
          </tbody>
          {doAno.length > 0 && (
            <tfoot>
              <tr>
                <td colSpan={2} style={{ fontWeight: 1000 }}>Total {ano}</td>
                <td className="num" style={{ fontWeight: 1000 }}>{brl(doAno.reduce((s, g) => s + g.valor, 0))}</td>
                <td colSpan={4}></td>
              </tr>
            </tfoot>
          )}
        </table>
      </div>

      <div className="das-card">
        <h3>Total por ano</h3>
        <table className="das-table">
          <thead>
            <tr><th>Ano</th><th className="num">Guias</th><th className="num">Total das guias</th><th className="num">Pago</th></tr>
          </thead>
          <tbody>
            {porAno.map(([a, v]) => (
              <tr key={a} style={{ cursor: "pointer" }} onClick={() => setAno(a)}>
                <td>{a}</td>
                <td className="num">{v.qtd}</td>
                <td className="num">{brl(v.total)}</td>
                <td className="num">{brl(v.pago)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
