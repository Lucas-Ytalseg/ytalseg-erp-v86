"""V18 — aba DAS: upload, preenchimento manual, marcar pago, duplicidade e exclusão.
Usa um PDF mínimo sem texto (o leitor não reconhece como DAS), então a guia cai no
fluxo manual — nenhum DAS real vai pro repositório."""

PDF_FAKE = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def _subir(client, nome="guia.pdf", conteudo=PDF_FAKE):
    return client.post("/das/upload", files=[("files", (nome, conteudo, "application/pdf"))]).json()


def test_pdf_nao_reconhecido_vai_para_manual_e_nao_grava(client):
    r = _subir(client)
    assert r["itens"] == [] and len(r["manuais"]) == 1
    assert client.get("/das").json()["guias"] == []


def test_fluxo_manual_pago_e_exclusao(client):
    token = _subir(client)["manuais"][0]["token"]
    res = client.post("/das/manual", json={"token": token, "competenciaMes": 11, "competenciaAno": 2026,
                                            "vencimento": "2026-12-21", "valor": 4482.40,
                                            "numeroDocumento": "07.20.26350.4494505-0"})
    assert res.status_code == 200
    item = res.json()["item"]
    assert item["status"] == "em_aberto" and item["valor"] == 4482.40 and item["temArquivo"]

    # mesmo token de novo -> recusado
    assert client.post("/das/manual", json={"token": token, "competenciaMes": 11, "competenciaAno": 2026,
                                             "vencimento": "2026-12-21", "valor": 1}).status_code == 409

    res = client.patch(f"/das/{item['id']}", json={"status": "pago", "dataPagamento": "2026-12-20"})
    assert res.json()["item"]["status"] == "pago" and res.json()["item"]["dataPagamento"] == "2026-12-20"
    assert client.patch(f"/das/{item['id']}", json={"status": "xyz"}).status_code == 400

    assert client.get(f"/das/{item['id']}/arquivo").status_code == 200
    assert len(client.get("/das", params={"ano": 2026}).json()["guias"]) == 1
    assert client.get("/das", params={"ano": 2025}).json()["guias"] == []

    # mesmo PDF subido de novo -> duplicado
    dup = _subir(client)
    assert dup["erros"] and dup["erros"][0]["duplicada"]

    assert client.delete(f"/das/{item['id']}").status_code == 200
    assert client.get("/das").json()["guias"] == []


def test_manual_exige_campos(client):
    token = _subir(client)["manuais"][0]["token"]
    res = client.post("/das/manual", json={"token": token, "competenciaMes": 0, "competenciaAno": 2026,
                                            "vencimento": "", "valor": 0})
    assert res.status_code == 400


def test_upload_recusa_nao_pdf(client):
    r = client.post("/das/upload", files=[("files", ("x.txt", b"oi", "text/plain"))]).json()
    assert r["erros"] and not r["itens"]


def test_dashboard_recebidos_sem_nota(client):
    """V19: lançamento recebido SEM nota entra em recebidosSemNota; o que bate com uma nota
    (mesmo cliente e valor) fica de fora pra não contar duas vezes."""
    from conftest import inserir_nota_direto
    base = {"referencia": "", "descricao": "", "status": "recebido", "mesReferencia": 11, "anoReferencia": 2026}
    client.post("/financeiro", json={**base, "cliente": "Cliente So Relatorio", "valor": 3900.0, "dataRecebimento": "2026-12-10"})
    client.post("/financeiro", json={**base, "cliente": "Cliente Com Nota", "valor": 5000.0, "dataRecebimento": "2026-12-10"})
    inserir_nota_direto(client.main, cliente="Cliente Com Nota", valor=5000.0, mes_referencia=11, ano_referencia=2026,
                        data_recebimento="2026-12-10")
    rec = client.get("/dashboard/financeiro-notas").json()["recebidosSemNota"]
    assert [r["cliente"] for r in rec] == ["Cliente So Relatorio"]
