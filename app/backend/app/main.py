from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Depends
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from datetime import datetime, timedelta, timezone

# Fuso: o Railway roda em UTC. Horário de registro (criado_em etc.) continua em UTC
# (a tela converte pra Brasília). Datas de calendário (envio, recebimento, emissão) e
# nomes de arquivo usam o horário de Brasília (UTC-3, sem horário de verão desde 2019)
# - senão, depois das 21h, o sistema gravava a data de amanhã.
_FUSO_BR = timezone(timedelta(hours=-3))

def _agora_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)

def _agora_br():
    return datetime.now(_FUSO_BR).replace(tzinfo=None)

def _hoje_br():
    return _agora_br().strftime("%Y-%m-%d")
import re
import json
import os
import shutil
import sqlite3
import calendar
import pdfplumber
import pytesseract
from pydantic import BaseModel
from typing import Optional, List
import uuid
from fastapi import Header
import secrets
import hashlib
import unicodedata
import difflib

app = FastAPI(title="YTALSEG Backend", version="8.0.0 PROFISSIONAL")

# ===== PREFIXO /api =====
# O frontend chama as rotas com prefixo /api (ex: /api/financeiro).
# As rotas do backend sao definidas sem o prefixo (ex: /financeiro).
# Este middleware remove o /api do caminho antes do roteamento, de forma
# que tanto /financeiro quanto /api/financeiro funcionem.
@app.middleware("http")
async def remover_prefixo_api(request, call_next):
    if request.scope["path"].startswith("/api/"):
        request.scope["path"] = request.scope["path"][4:]  # remove "/api"
    elif request.scope["path"] == "/api":
        request.scope["path"] = "/"
    return await call_next(request)

# ===== CORS MIDDLEWARE (FIXED) =====
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ===== PATHS =====
try:
    BASE_DIR = Path(__file__).resolve().parent
except NameError:
    BASE_DIR = Path.cwd()

# Ordem de prioridade: DATA_DIR (Railway/produção) > LOCALAPPDATA (Windows) > home
# No Railway, defina a env var DATA_DIR para um volume persistente, ex: /data
_base_data = os.getenv("DATA_DIR") or os.getenv("LOCALAPPDATA") or str(Path.home())
DATA_DIR = Path(_base_data) / "YTALSEG"
DATA_DIR.mkdir(parents=True, exist_ok=True)

UPLOAD_DIR = DATA_DIR / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

UPLOAD_RELATORIOS_DIR = UPLOAD_DIR / "relatorios"
UPLOAD_RELATORIOS_DIR.mkdir(parents=True, exist_ok=True)

UPLOAD_NOTAS_DIR = UPLOAD_DIR / "notas"
UPLOAD_NOTAS_DIR.mkdir(parents=True, exist_ok=True)

# V16: PDFs cuja extração ficou incompleta esperam aqui até o admin completar os dados
# à mão (nenhum registro é criado no banco antes disso).
UPLOAD_NOTAS_PENDENTES_DIR = UPLOAD_NOTAS_DIR / "_pendentes"
UPLOAD_NOTAS_PENDENTES_DIR.mkdir(parents=True, exist_ok=True)

MAX_UPLOAD_SIZE = 15 * 1024 * 1024  # 15 MB

BACKUP_DIR = DATA_DIR / "backups"
BACKUP_DIR.mkdir(parents=True, exist_ok=True)

EMPRESAS_PATH = DATA_DIR / "empresas.json"
DB_PATH = DATA_DIR / "ytalseg_erp.db"

POPPLER_PATH = r"C:\Users\lucas\Downloads\Release-25.12.0-0\poppler-25.12.0\Library\bin"
TESSERACT_PATH = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

# No Windows local usa o caminho fixo do Tesseract; no Linux/Railway (Dockerfile instala
# tesseract-ocr via apt) o binário já está no PATH, então não precisa configurar nada.
if Path(TESSERACT_PATH).exists():
    pytesseract.pytesseract.tesseract_cmd = TESSERACT_PATH

# ===== EMPRESA PADRÃO =====
EMPRESA_ATUAL = {
    "nome": "GEOAMBIENTAL",
    "cnpj": "05.453.862/0001-93",
    "diaria_diurna": 560.00,
    "diaria_normal": 560.00,
    "diaria_noturna": 560.00,
    "sabado": 400.00,
    "domingo_feriado": 350.00,
    "hora_20": 672.00,
    "hora_50": 840.00,
    "hora_100": 1120.00,
    "adicional_noturno": 140.00,
    "usa_adicional_noturno": True,
    "feriado_usa_valor_domingo": True,
}

def carregar_empresas():
    if not EMPRESAS_PATH.exists():
        empresas_padrao = {"geoambiental": EMPRESA_ATUAL}
        EMPRESAS_PATH.write_text(json.dumps(empresas_padrao, indent=2, ensure_ascii=False), encoding="utf-8")
    return json.loads(EMPRESAS_PATH.read_text(encoding="utf-8"))

def salvar_empresas(empresas: dict):
    EMPRESAS_PATH.write_text(json.dumps(empresas, indent=2, ensure_ascii=False), encoding="utf-8")

def gerar_id_empresa(nome: str):
    base = re.sub(r"[^a-z0-9]+", "_", nome.lower()).strip("_")
    return base or "empresa"

class EmpresaPayload(BaseModel):
    id: Optional[str] = None
    nome: str
    cnpj: str = ""
    telefone: str = ""
    diaria_diurna: float = 0
    diaria_noturna: float = 0
    sabado: float = 0
    domingo_feriado: float = 0
    hora_20: float = 0
    hora_50: float = 0
    hora_100: float = 0
    adicional_noturno: float = 0
    usa_adicional_noturno: bool = True
    feriado_usa_valor_domingo: bool = True

def obter_empresa(empresa_id: str):
    empresas = carregar_empresas()
    return empresas.get(empresa_id) or empresas.get("geoambiental") or list(empresas.values())[0]

# ===== MÊS/ANO DE REFERÊNCIA (competência) =====
MESES_PT = {
    "janeiro": 1, "fevereiro": 2, "marco": 3, "março": 3, "abril": 4,
    "maio": 5, "junho": 6, "julho": 7, "agosto": 8, "setembro": 9,
    "outubro": 10, "novembro": 11, "dezembro": 12,
}

def parse_mes_ano_referencia(referencia: str, fallback_data: str = ""):
    """Extrai mês/ano de competência de um texto livre (ex: 'Junho / 2026').
    Se não conseguir, usa o mês/ano da data informada como fallback."""
    texto = (referencia or "").lower()
    mes_encontrado = None
    for nome, numero in MESES_PT.items():
        if nome in texto:
            mes_encontrado = numero
            break
    ano_match = re.search(r"(20\d{2})", texto)
    ano_encontrado = int(ano_match.group(1)) if ano_match else None

    if mes_encontrado and ano_encontrado:
        return mes_encontrado, ano_encontrado

    try:
        if fallback_data:
            d = datetime.fromisoformat(fallback_data[:10])
            return mes_encontrado or d.month, ano_encontrado or d.year
    except Exception:
        pass

    hoje = _agora_br()
    return mes_encontrado or hoje.month, ano_encontrado or hoje.year

def parse_mes_ano_sem_fallback(referencia: str):
    """Como parse_mes_ano_referencia, mas sem chutar o mês/ano de hoje quando não
    encontra os dois no texto — melhor deixar em branco (o usuário revisa e corrige
    no histórico) do que registrar uma competência errada pra um documento antigo."""
    texto = (referencia or "").lower()
    mes_encontrado = None
    for nome, numero in MESES_PT.items():
        if nome in texto:
            mes_encontrado = numero
            break
    ano_match = re.search(r"(20\d{2})", texto)
    ano_encontrado = int(ano_match.group(1)) if ano_match else None
    if mes_encontrado and ano_encontrado:
        return mes_encontrado, ano_encontrado
    return None, None

# ===== EXTRAÇÃO DE PDF (upload de relatórios antigos e notas fiscais) =====
def extrair_texto_pdf(caminho: Path) -> str:
    """Extrai todo o texto de um PDF. Primeiro tenta a camada de texto nativa (rápido — é o caso dos
    relatórios da própria YTALSEG, gerados via impressão do navegador). Se o PDF não tiver texto
    selecionável (comum em notas fiscais da Prefeitura, que muitas vezes são vetorizadas/escaneadas),
    cai para OCR renderizando cada página como imagem. Nunca lança exceção — string vazia em caso de
    erro, pra sempre cair no preenchimento manual."""
    texto_nativo = ""
    try:
        partes = []
        with pdfplumber.open(caminho) as pdf:
            for pagina in pdf.pages:
                partes.append(pagina.extract_text() or "")
        texto_nativo = "\n".join(partes)
    except Exception:
        texto_nativo = ""

    if len(texto_nativo.strip()) >= 30:
        return texto_nativo

    try:
        partes_ocr = []
        with pdfplumber.open(caminho) as pdf:
            for pagina in pdf.pages:
                imagem = pagina.to_image(resolution=300).original
                partes_ocr.append(pytesseract.image_to_string(imagem, lang="por"))
        return "\n".join(partes_ocr)
    except Exception:
        return texto_nativo

def _valor_brl_para_float(valor_str: str) -> float:
    try:
        limpo = valor_str.strip().replace(".", "").replace(",", ".")
        return float(limpo)
    except Exception:
        return 0.0

def _data_br_para_iso(data_br: str) -> str:
    try:
        d, m, a = data_br.strip().split("/")
        return f"{a}-{m.zfill(2)}-{d.zfill(2)}"
    except Exception:
        return ""

def _validar_pdf_upload(conteudo: bytes, nome_original: str):
    """Retorna uma mensagem de erro (string) se o arquivo for inválido, ou None se estiver ok."""
    if not (nome_original or "").lower().endswith(".pdf"):
        return "Envie apenas arquivos PDF."
    if not conteudo.startswith(b"%PDF"):
        return "Arquivo não parece ser um PDF válido."
    if len(conteudo) > MAX_UPLOAD_SIZE:
        return f"Arquivo maior que {MAX_UPLOAD_SIZE // (1024 * 1024)}MB."
    return None

def _normalizar_ascii(s: str) -> str:
    troca = str.maketrans("áâãàéêíóôõúç", "aaaaeeiooouc")
    return re.sub(r"[^a-z]", "", (s or "").lower().translate(troca))

def _extrair_colunas_info_relatorio_por_posicao(caminho: Path) -> dict:
    """O cabeçalho do relatório de horas (Relatorios.tsx, bloco .info) é um grid CSS
    de 4 colunas na mesma linha visual ("Empresa / Cliente", "Mês / Referência",
    "Responsáveis técnicos", "Arquivo processado"). Quando o PDF é gerado via
    impressão do navegador, essas 4 colunas costumam quebrar em várias linhas de
    texto (nome de cliente comprido, rótulo "Responsáveis técnicos" quebrando em 2
    linhas etc.) — então nem a extração de texto simples nem uma extração "com
    layout" (que só preserva espaçamento de UMA linha) dão conta de reconstruir o
    conteúdo de cada coluna corretamente.

    Por isso esta função usa a POSIÇÃO (x0) de cada palavra no PDF (via
    pdfplumber.extract_words) pra descobrir onde cada uma das 4 colunas começa
    (a partir da primeira palavra de cada rótulo) e agrupa todas as palavras
    dentro da faixa horizontal de cada coluna, em qualquer linha, reconstruindo o
    texto de cada célula mesmo com quebras de linha. A fatia vertical (onde o
    bloco de cabeçalho termina e o corpo do relatório começa) é achada pelo maior
    espaço vertical entre linhas logo abaixo do cabeçalho — a quebra pro próximo
    bloco (margem CSS) é sempre bem maior que o espaçamento entre linhas dentro
    da própria célula."""
    try:
        with pdfplumber.open(caminho) as pdf:
            if not pdf.pages:
                return {}
            palavras = pdf.pages[0].extract_words(use_text_flow=False, keep_blank_chars=False)
    except Exception:
        return {}
    if not palavras:
        return {}

    alvos = {
        "cliente": "empresa",
        "referencia": "mes",
        "responsaveis": "responsaveis",
        "arquivo": "arquivo",
    }
    ancoras = {}
    for chave, alvo in alvos.items():
        for w in palavras:
            if _normalizar_ascii(w["text"]) == alvo:
                ancoras[chave] = (w["x0"], w["top"])
                break
    if len(ancoras) < 4:
        return {}

    colunas_ordenadas = sorted(ancoras.items(), key=lambda item: item[1][0])
    topo_cabecalho = min(top for _, (_, top) in ancoras.items())

    candidatas = sorted([w for w in palavras if w["top"] >= topo_cabecalho - 1], key=lambda w: w["top"])
    tops_unicos = sorted({round(w["top"], 1) for w in candidatas})

    limite_inferior = tops_unicos[-1] if tops_unicos else topo_cabecalho
    janela = tops_unicos[:16]
    if len(janela) > 1:
        gaps = [(janela[i] - janela[i - 1], janela[i - 1]) for i in range(1, len(janela))]
        maior_gap_top = max(gaps, key=lambda g: g[0])[1]
        limite_inferior = maior_gap_top

    bloco = [w for w in candidatas if w["top"] <= limite_inferior + 1]

    valores_por_coluna: dict = {chave: [] for chave, _ in colunas_ordenadas}
    for w in bloco:
        for idx, (chave, (x_ini, _)) in enumerate(colunas_ordenadas):
            x_fim = colunas_ordenadas[idx + 1][1][0] if idx + 1 < len(colunas_ordenadas) else float("inf")
            if x_ini - 3 <= w["x0"] < x_fim - 3:
                valores_por_coluna[chave].append(w)
                break

    def montar_texto(lista_palavras):
        lista_ordenada = sorted(lista_palavras, key=lambda w: (round(w["top"], 1), w["x0"]))
        return " ".join(w["text"] for w in lista_ordenada)

    resultado = {}
    m_cliente = re.search(r"Empresa\s*/\s*Cliente\s*(.*)", montar_texto(valores_por_coluna.get("cliente", [])), re.IGNORECASE | re.DOTALL)
    if m_cliente:
        cliente = re.split(r"CNPJ\s*:", m_cliente.group(1), maxsplit=1, flags=re.IGNORECASE)[0]
        resultado["cliente"] = cliente.strip()

    m_ref = re.search(r"M[êe]s\s*/\s*Refer[êe]ncia\s*(.*)", montar_texto(valores_por_coluna.get("referencia", [])), re.IGNORECASE | re.DOTALL)
    if m_ref:
        resultado["referencia"] = m_ref.group(1).strip()

    return resultado

def parse_relatorio_ytalseg(texto: str, caminho: Optional[Path] = None):
    """Tenta reconhecer um PDF como um relatório gerado pelo próprio ERP YTALSEG
    (impresso via window.print() e salvo como PDF pelo usuário). Retorna None se a
    assinatura do relatório não for encontrada — o formulário fica em branco pro
    usuário preencher manualmente.

    Usa o título "RELATÓRIO DE HORAS" como assinatura (em vez do texto de discriminação
    de serviços, que também aparece nas notas fiscais emitidas — o texto é copiado de lá
    pro portal da Prefeitura, então não serve pra diferenciar os dois tipos de PDF)."""
    if not texto or "YTALSEG" not in texto or "RELATÓRIO DE HORAS" not in texto:
        return None

    texto_limpo = texto.replace("\xa0", " ")
    dados = {"cliente": "", "referencia": "", "valor": 0.0, "tipo": "Cliente"}

    colunas = _extrair_colunas_info_relatorio_por_posicao(caminho) if caminho else {}
    dados["cliente"] = colunas.get("cliente", "")
    dados["referencia"] = colunas.get("referencia", "")

    if not dados["cliente"]:
        m_cliente = re.search(r"Empresa\s*/\s*Cliente\s*\n?\s*([^\n]+)", texto_limpo)
        if m_cliente:
            dados["cliente"] = m_cliente.group(1).strip()

    if not dados["referencia"]:
        m_ref = re.search(r"M[êe]s\s*/\s*Refer[êe]ncia\s*\n?\s*([^\n]+)", texto_limpo, re.IGNORECASE)
        if m_ref:
            dados["referencia"] = m_ref.group(1).strip()

    # Valor: ancorado no rótulo "VALOR DA NOTA" (aparece 2x: resumo e rodapé) em vez
    # de simplesmente pegar o último "R$" do documento — mais preciso e resiliente
    # a qualquer texto extra depois do total. Mantém o comportamento antigo (último
    # R$ do documento) só como fallback, se o rótulo não for encontrado.
    valor_encontrado = None
    for m_label in re.finditer(r"VALOR\s+DA\s+NOTA", texto_limpo, re.IGNORECASE):
        janela = texto_limpo[m_label.end(): m_label.end() + 60]
        m_valor = re.search(r"R\$\s*([\d.]+,\d{2})", janela)
        if m_valor:
            valor_encontrado = m_valor.group(1)
    if valor_encontrado:
        dados["valor"] = _valor_brl_para_float(valor_encontrado)
    else:
        valores = re.findall(r"R\$\s*([\d.]+,\d{2})", texto_limpo)
        if valores:
            dados["valor"] = _valor_brl_para_float(valores[-1])

    if "Diurna" in texto_limpo and "Noturna" in texto_limpo and "Adic. 25%" in texto_limpo:
        dados["tipo"] = "Interno"

    return dados

def _janela_apos(texto: str, label_regex: str, tamanho: int = 150) -> str:
    """Retorna o trecho de texto logo após um rótulo. Usado em vez de âncoras de linha
    fixas porque OCR de layout em caixas (como a NFS-e) intercala rótulo/valor com outros
    textos vizinhos na mesma linha, então "próxima linha" não é confiável."""
    m = re.search(label_regex, texto, re.IGNORECASE)
    if not m:
        return ""
    return texto[m.end(): m.end() + tamanho]

def parse_nfse_sp(texto: str):
    """Extrai os campos de uma NFS-e da Prefeitura de São Paulo. Nunca lança exceção —
    campos não encontrados voltam vazios/None pra permitir preenchimento manual."""
    dados = {
        "numeroNota": "", "cliente": "", "cnpjTomador": "", "mesReferencia": None,
        "anoReferencia": None, "dataEmissao": "", "vencimento": "", "valor": 0.0,
        "codigoVerificacao": "",
    }
    if not texto:
        return dados

    texto_limpo = texto.replace("\xa0", " ")

    janela_num = _janela_apos(texto_limpo, r"N[uú]mero da Nota", 120)
    m_num = re.search(r"\b(\d{6,})\b", janela_num)
    if m_num:
        dados["numeroNota"] = m_num.group(1).strip()

    janela_emissao = _janela_apos(texto_limpo, r"Data e Hora de Emiss[ãa]o", 150)
    m_emissao = re.search(r"(\d{2}/\d{2}/\d{4})(?:\s+\d{2}:\d{2}:\d{2})?", janela_emissao)
    if m_emissao:
        dados["dataEmissao"] = _data_br_para_iso(m_emissao.group(1))

    janela_verif = _janela_apos(texto_limpo, r"C[óo]digo de Verifica[çc][ãa]o", 150)
    m_verif = re.search(r"([A-Z0-9]{4}-[A-Z0-9]{4})", janela_verif)
    if m_verif:
        dados["codigoVerificacao"] = m_verif.group(1).strip()

    m_secao_tomador = re.search(
        r"TOMADOR DE SERVI[ÇC]OS(.*?)(?:DISCRIMINA[ÇC][ÃA]O|INTERMEDI[ÁA]RIO|$)", texto_limpo, re.DOTALL
    )
    bloco_tomador = m_secao_tomador.group(1) if m_secao_tomador else texto_limpo

    m_nome = re.search(r"Raz[ãa]o Social:\s*([^\n]+)", bloco_tomador)
    if m_nome:
        dados["cliente"] = m_nome.group(1).strip()

    m_cnpj = re.search(r"CPF/CNPJ:\s*([\d./-]+)", bloco_tomador)
    if m_cnpj:
        dados["cnpjTomador"] = m_cnpj.group(1).strip()

    m_valor = re.search(r"VALOR TOTAL DO SERVI[ÇC]O\s*=?\s*R\$\s*([\d.]+,\d{2})", texto_limpo)
    if m_valor:
        dados["valor"] = _valor_brl_para_float(m_valor.group(1))

    # V16: mês de referência e vencimento vêm SEMPRE do texto da discriminação
    # ("DURANTE O MÊS DE SETEMBRO DE 2026. VENCIMENTO 05/10/2026") — nunca da data de
    # emissão (nota emitida em outubro refere-se a setembro).
    mes, ano, venc = _extrair_referencia_e_vencimento(texto_limpo)
    dados["mesReferencia"], dados["anoReferencia"] = mes, ano
    dados["vencimento"] = venc

    # V16: campos novos (o padrão antigo também traz um identificador nacional de 50 dígitos)
    m_chave = re.search(r"Identificador Nacional:?\s*(\d{50})", texto_limpo, re.IGNORECASE)
    dados["chaveAcesso"] = m_chave.group(1) if m_chave else ""
    m_cod = re.search(r"C[óo]digo do Servi[çc]o\s*\n?\s*(\d{4,5})\b", texto_limpo, re.IGNORECASE)
    dados["codigoTributacao"] = m_cod.group(1) if m_cod else ""
    dados["cliente"] = _corrigir_mojibake(dados["cliente"])

    return dados

# ===== V16: NFS-e PADRÃO NACIONAL (DANFSe v2.0 — Emissor Nacional, nfse.gov.br) =====
PADRAO_SP = "sp_prefeitura"
PADRAO_NACIONAL = "nacional_danfse"
PADRAO_MANUAL = "manual"

_MESES_REGEX = "JANEIRO|FEVEREIRO|MARCO|ABRIL|MAIO|JUNHO|JULHO|AGOSTO|SETEMBRO|OUTUBRO|NOVEMBRO|DEZEMBRO"

def _sem_acento(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c))

def _corrigir_mojibake(s: str) -> str:
    """Conserta texto UTF-8 que foi lido como Latin-1/CP1252 (ex: 'AUTOMAÃ‡ÃƒO' -> 'AUTOMAÇÃO').
    Só mexe em palavras que tenham a 'assinatura' desse erro (Ã/Â seguido de um caractere
    de continuação), e só aceita a troca se a decodificação der certo — nunca piora o texto."""
    if not s or not re.search(r"[ÃÂ][\u0080-¿ŒœŠšŸŽžƒˆ˜–-›€™]", s):
        return s

    def _tentar(m):
        palavra = m.group(0)
        for codec in ("cp1252", "latin-1"):
            try:
                return palavra.encode(codec).decode("utf-8")
            except Exception:
                continue
        return palavra

    return re.sub(r"\S+", _tentar, s)

def _extrair_referencia_e_vencimento(texto: str):
    """Mês/ano de referência e vencimento a partir do texto da descrição do serviço.
    Funciona com e sem espaços entre as palavras ('MÊS DE OUTUBRO DE 2026' ou
    'MÊSDEOUTUBRODE2026') e com/sem acento. Devolve (None, None, '') se não achar —
    nunca chuta a data de emissão."""
    t = _sem_acento(texto or "").upper()
    mes = ano = None
    # Aceita mais de um mês na mesma nota ("MÊS DE MARÇO E ABRIL DE 2026", nota que
    # junta dois relatórios) — usa o ÚLTIMO mês citado, igual ao lançamento no Financeiro.
    m = re.search(
        rf"MES(?:ES)?\s*DE\s*((?:{_MESES_REGEX})(?:\s*(?:,|E|/|A)\s*(?:{_MESES_REGEX}))*)\s*(?:DE|/)?\s*(20\d{{2}})", t
    )
    if m:
        meses_citados = re.findall(_MESES_REGEX, m.group(1))
        mes = MESES_PT.get(meses_citados[-1].lower())
        ano = int(m.group(2))
    venc = ""
    m_v = re.search(r"VENCIMENTO\s*(?:EM|:)?\s*(\d{2}/\d{2}/\d{4})", t)
    if m_v:
        venc = _data_br_para_iso(m_v.group(1))
    return mes, ano, venc

def detectar_padrao_nfse(texto: str) -> str:
    """Identifica o layout da nota pelos marcadores fixos de cada padrão. Compara sem
    espaços e sem acento (o PDF nacional sai com as palavras grudadas)."""
    t = re.sub(r"\s+", "", _sem_acento(texto or "").upper())
    if "DANFSE" in t and ("DOCUMENTOAUXILIARDANFS-E" in t or "CHAVEDEACESSODANFS-E" in t):
        return PADRAO_NACIONAL
    if "PREFEITURADOMUNICIPIODESAOPAULO" in t and "NOTAFISCALELETRONICADESERVICOS" in t:
        return PADRAO_SP
    return ""

def _norm_rotulo(s: str) -> str:
    s = _sem_acento(s or "").upper()
    s = re.sub(r"\s*/\s*", " / ", s)
    return re.sub(r"\s+", " ", s).strip()

def _linhas_grade_pdf(caminho: Path) -> list:
    """Lê o PDF como uma grade: lista de linhas, cada linha = lista de células
    {x0, texto}. Células são separadas por espaços horizontais grandes (> 6pt) — o
    DANFSe é uma tabela de 4 colunas, com o rótulo numa linha e o valor logo abaixo."""
    linhas = []
    try:
        with pdfplumber.open(caminho) as pdf:
            for pagina in pdf.pages:
                palavras = sorted(pagina.extract_words(x_tolerance=1), key=lambda w: (w["top"], w["x0"]))
                grupos, atual, top_atual = [], [], None
                for w in palavras:
                    if top_atual is None or abs(w["top"] - top_atual) > 2.5:
                        if atual:
                            grupos.append(atual)
                        atual, top_atual = [w], w["top"]
                    else:
                        atual.append(w)
                if atual:
                    grupos.append(atual)
                for g in grupos:
                    g.sort(key=lambda w: w["x0"])
                    celulas = []
                    for w in g:
                        if celulas and w["x0"] - celulas[-1]["x1"] <= 6:
                            celulas[-1]["texto"] += " " + w["text"]
                            celulas[-1]["x1"] = w["x1"]
                        else:
                            celulas.append({"x0": w["x0"], "x1": w["x1"], "texto": w["text"]})
                    linhas.append(celulas)
    except Exception:
        return []
    return linhas

def _valor_abaixo(linhas: list, rotulo: str, a_partir: int = 0):
    """Procura a célula cujo texto é EXATAMENTE o rótulo (comparação exata, nunca por
    pedaço — 'VALOR LÍQUIDO DA NFS-e' não casa com 'VALOR LÍQUIDO DA NFS-e + IBS/CBS')
    e devolve (índice da linha, texto da célula alinhada na linha de baixo)."""
    alvo = _norm_rotulo(rotulo)
    for i in range(a_partir, len(linhas)):
        celulas = linhas[i]
        for j, c in enumerate(celulas):
            if _norm_rotulo(c["texto"]) != alvo:
                continue
            x_ini = c["x0"] - 5
            x_fim = celulas[j + 1]["x0"] - 5 if j + 1 < len(celulas) else float("inf")
            if i + 1 >= len(linhas):
                return i, ""
            for v in linhas[i + 1]:
                if x_ini <= v["x0"] < x_fim:
                    return i, v["texto"].strip()
            return i, ""
    return -1, ""

def _indice_linha_com(linhas: list, rotulo: str, a_partir: int = 0) -> int:
    alvo = _norm_rotulo(rotulo)
    for i in range(a_partir, len(linhas)):
        if any(_norm_rotulo(c["texto"]) == alvo for c in linhas[i]):
            return i
    return -1

def _valor_monetario(celula: str):
    m = re.search(r"R\$\s*([\d.]+,\d{2})", celula or "")
    return _valor_brl_para_float(m.group(1)) if m else None

def parse_danfse_nacional(caminho: Path):
    """Extrai os campos de um DANFSe v2.0 (Emissor Nacional). Nunca lança exceção."""
    dados = {
        "numeroNota": "", "cliente": "", "cnpjTomador": "", "mesReferencia": None,
        "anoReferencia": None, "dataEmissao": "", "vencimento": "", "valor": 0.0,
        "codigoVerificacao": "", "chaveAcesso": "", "codigoTributacao": "",
        "competencia": "", "situacao": "", "avisos": [],
    }
    linhas = _linhas_grade_pdf(caminho)
    if not linhas:
        return dados

    _, numero = _valor_abaixo(linhas, "NÚMERO DA NFS-e")
    if re.fullmatch(r"\d{1,15}", numero or ""):
        dados["numeroNota"] = numero

    _, chave = _valor_abaixo(linhas, "CHAVE DE ACESSO DA NFS-e")
    m_chave = re.search(r"\d{50}", chave or "")
    if m_chave:
        dados["chaveAcesso"] = m_chave.group(0)

    _, competencia = _valor_abaixo(linhas, "COMPETÊNCIA DA NFS-e")
    m = re.search(r"\d{2}/\d{2}/\d{4}", competencia or "")
    if m:
        dados["competencia"] = _data_br_para_iso(m.group(0))

    _, emissao = _valor_abaixo(linhas, "DATA E HORA DA EMISSÃO DA NFS-e")
    m = re.search(r"\d{2}/\d{2}/\d{4}", emissao or "")
    if m:
        dados["dataEmissao"] = _data_br_para_iso(m.group(0))

    _, situacao = _valor_abaixo(linhas, "SITUAÇÃO DA NFS-e")
    dados["situacao"] = situacao

    # Tomador: os rótulos "CNPJ / CPF / NIF" e "Nome / Nome Empresarial" aparecem também
    # no bloco do prestador — por isso a busca começa na linha do "TOMADOR / ADQUIRENTE".
    i_tomador = _indice_linha_com(linhas, "TOMADOR / ADQUIRENTE")
    if i_tomador >= 0:
        _, cnpj = _valor_abaixo(linhas, "CNPJ / CPF / NIF", i_tomador)
        if re.search(r"\d", cnpj or ""):
            dados["cnpjTomador"] = cnpj
        i_nome, nome = _valor_abaixo(linhas, "Nome / Nome Empresarial", i_tomador)
        # nome comprido pode quebrar em mais uma linha (só a 1ª coluna preenchida)
        if nome and 0 <= i_nome and i_nome + 2 < len(linhas):
            prox = linhas[i_nome + 2]
            if len(prox) == 1 and _norm_rotulo(prox[0]["texto"]) not in ("ENDERECO", "ENDERECO E-MAIL"):
                if abs(prox[0]["x0"] - linhas[i_nome + 1][0]["x0"]) < 5:
                    nome = f"{nome} {prox[0]['texto']}"
        dados["cliente"] = _corrigir_mojibake(re.sub(r"\s+", " ", nome or "").strip())

    _, cod_trib = _valor_abaixo(linhas, "Código de Tributação Nacional/Municipal")
    if cod_trib and cod_trib != "-":
        dados["codigoTributacao"] = re.sub(r"\s*/\s*", " / ", cod_trib)

    # Armadilha do valor: só rótulos EXATOS. "VALOR LÍQUIDO DA NFS-e + IBS/CBS" (vem
    # R$ 0,00) é outra célula e nunca é lida. Prioridade: valor da operação (bruto, igual
    # ao "VALOR TOTAL DO SERVIÇO" do padrão antigo, que é o que o Financeiro usa).
    _, v_oper = _valor_abaixo(linhas, "VALOR DA OPERAÇÃO / SERVIÇO")
    _, v_total = _valor_abaixo(linhas, "VALOR TOTAL DA NFS-e")
    _, v_liq = _valor_abaixo(linhas, "VALOR LÍQUIDO DA NFS-e")
    oper, total, liq = _valor_monetario(v_oper), _valor_monetario(v_total), _valor_monetario(v_liq)
    valor = next((v for v in (oper, total, liq) if v), 0.0)
    dados["valor"] = valor or 0.0
    if valor and liq and abs(liq - valor) >= 0.01:
        dados["avisos"].append(
            f"Valor líquido da nota (R$ {liq:.2f}) é diferente do valor do serviço (R$ {valor:.2f}) — houve retenção. Confira."
        )

    # Mês de referência e vencimento: só do texto da descrição do serviço
    texto_espacado = "\n".join(" ".join(c["texto"] for c in l) for l in linhas)
    m_desc = re.search(r"Descri[çc][ãa]o do Servi[çc]o(.*?)(?:TRIBUTA[ÇC][ÃA]O MUNICIPAL|$)", texto_espacado, re.DOTALL | re.IGNORECASE)
    descricao = m_desc.group(1) if m_desc else texto_espacado
    mes, ano, venc = _extrair_referencia_e_vencimento(descricao)
    dados["mesReferencia"], dados["anoReferencia"], dados["vencimento"] = mes, ano, venc
    return dados

def extrair_nfse(caminho: Path) -> dict:
    """Detecta o padrão da nota e aplica o extrator certo. Sempre devolve um dict com
    'padrao' ('' quando não reconheceu) e os campos (vazios quando não achou)."""
    texto = extrair_texto_pdf(caminho)
    padrao = detectar_padrao_nfse(texto)
    if padrao == PADRAO_NACIONAL:
        dados = parse_danfse_nacional(caminho)
    elif padrao == PADRAO_SP:
        dados = parse_nfse_sp(texto)
        dados.setdefault("competencia", "")
        dados.setdefault("situacao", "")
        dados.setdefault("avisos", [])
    else:
        dados = parse_nfse_sp("")
        dados.update({"chaveAcesso": "", "codigoTributacao": "", "competencia": "", "situacao": "", "avisos": []})
    dados["padrao"] = padrao
    return dados

def campos_essenciais_faltando(dados: dict) -> list:
    """Uma nota só é gravada com número, cliente, valor > 0 e mês/ano de referência.
    Registro vazio (cliente '-', R$ 0,00) é pior que um erro visível."""
    faltando = []
    if not str(dados.get("numeroNota") or "").strip():
        faltando.append("número da nota")
    if not str(dados.get("cliente") or "").strip():
        faltando.append("cliente")
    try:
        valor_ok = float(dados.get("valor") or 0) > 0
    except Exception:
        valor_ok = False
    if not valor_ok:
        faltando.append("valor (veio zero ou vazio)")
    if not dados.get("mesReferencia") or not dados.get("anoReferencia"):
        faltando.append("mês/ano de referência")
    return faltando

def _so_digitos(s) -> str:
    return re.sub(r"\D", "", str(s or ""))

_SUFIXOS_SOCIETARIOS = {"LTDA", "ME", "EPP", "SA", "EIRELI", "MEI"}

def normalizar_nome_cliente(nome: str) -> str:
    """Forma canônica do nome pra comparação: sem acento, maiúsculo, sem pontuação,
    sem espaços duplicados e sem sufixos societários (LTDA, ME, EPP, S/A, S.A., EIRELI)."""
    s = _sem_acento(_corrigir_mojibake(nome or "")).upper()
    s = re.sub(r"\bS\s*[/.]\s*A\b\.?", " SA ", s)
    s = s.replace("SOCIEDADE ANONIMA", " SA ")
    s = re.sub(r"[^A-Z0-9 ]+", " ", s)
    palavras = s.split()
    while palavras and palavras[-1] in _SUFIXOS_SOCIETARIOS:
        palavras.pop()
    return " ".join(palavras)

def _cliente_bate(a, b, cnpj_a: str = "", cnpj_b: str = "") -> bool:
    """Mesmo cliente? 1º pelo CNPJ (quando os dois lados têm), 2º pelo nome normalizado
    (substring nos dois sentidos, como antes), 3º tolerância a erro de digitação na 1ª
    palavra (ex: BAGERTECH x BARGETECH)."""
    da, db = _so_digitos(cnpj_a), _so_digitos(cnpj_b)
    if len(da) >= 11 and len(db) >= 11:
        return da == db
    na, nb = normalizar_nome_cliente(a), normalizar_nome_cliente(b)
    if not na or not nb:
        return False
    if na in nb or nb in na:
        return True
    pa, pb = na.split()[0], nb.split()[0]
    if len(pa) >= 6 and len(pb) >= 6 and difflib.SequenceMatcher(None, pa, pb).ratio() >= 0.85:
        return True
    return False

def _buscar_candidatos(conn, tabela: str, coluna_vinculo: str, cliente: str, valor: float, mes, ano, excluir_id: Optional[str] = None):
    """Generaliza o match usado nas sugestões de vínculo (cliente substring nos dois
    sentidos + valor ±R$0,01, priorizando bater mês/ano) pra qualquer uma das 3 tabelas
    (financeiro/notas_fiscais/historico_pdfs), excluindo quem já está vinculado naquela
    coluna. Candidatos com mês/ano exatos vêm primeiro."""
    if not cliente:
        return []
    ja_vinculados = {
        r[0] for r in conn.execute(
            f"SELECT {coluna_vinculo} FROM vinculos WHERE {coluna_vinculo} IS NOT NULL"
        ).fetchall()
    }
    linhas = conn.execute(f"SELECT * FROM {tabela}").fetchall()
    exatos, aproximados = [], []
    for r in linhas:
        if r["id"] == excluir_id or r["id"] in ja_vinculados:
            continue
        if not _cliente_bate(cliente, r["cliente"]):
            continue
        if abs((r["valor"] or 0) - (valor or 0)) >= 0.01:
            continue
        r_mes = r["mes_referencia"] if "mes_referencia" in r.keys() else None
        r_ano = r["ano_referencia"] if "ano_referencia" in r.keys() else None
        mes_ok = bool(mes) and bool(ano) and r_mes == mes and r_ano == ano
        (exatos if mes_ok else aproximados).append(r)
    return exatos + aproximados

def sugerir_financeiro(cliente: str, valor: float, mes, ano):
    """Sugere um lançamento do financeiro que pode corresponder a uma nota fiscal recém-importada."""
    conn = conectar_db()
    candidatos = _buscar_candidatos(conn, "financeiro", "lancamento_id", cliente, valor, mes, ano)
    conn.close()
    return candidatos[0]["id"] if candidatos else None

def _classificar_financeiro(status: str) -> str:
    if status == "recebido":
        return "recebido"
    if status == "nota_cancelada":
        return "cancelado"
    return "aberto"

def _classificar_nota(cancelada, data_recebimento) -> str:
    if cancelada:
        return "cancelado"
    if data_recebimento:
        return "recebido"
    return "aberto"

def _aplicar_classe_no_financeiro(conn, financeiro_id: str, classe: str, data_referencia: str):
    if classe == "recebido":
        conn.execute(
            "UPDATE financeiro SET status = 'recebido', data_recebimento = ? WHERE id = ?",
            (data_referencia or _hoje_br(), financeiro_id),
        )
    elif classe == "cancelado":
        conn.execute("UPDATE financeiro SET status = 'nota_cancelada' WHERE id = ?", (financeiro_id,))
    else:
        # aberto: só desfaz se estava em recebido/nota_cancelada - preserva status
        # intermediário (cobrado, negociacao etc.) que não tem equivalente na nota.
        conn.execute(
            "UPDATE financeiro SET status = 'pendente', data_recebimento = '' "
            "WHERE id = ? AND status IN ('recebido', 'nota_cancelada')",
            (financeiro_id,),
        )

def _aplicar_classe_na_nota(conn, nota_id: str, classe: str, data_referencia: str):
    if classe == "recebido":
        conn.execute(
            "UPDATE notas_fiscais SET cancelada = 0, data_recebimento = ? WHERE id = ?",
            (data_referencia or _hoje_br(), nota_id),
        )
    elif classe == "cancelado":
        conn.execute("UPDATE notas_fiscais SET cancelada = 1 WHERE id = ?", (nota_id,))
    else:
        conn.execute(
            "UPDATE notas_fiscais SET cancelada = 0, data_recebimento = '' WHERE id = ?",
            (nota_id,),
        )

def _lancamentos_da_nota(conn, nota_id: str) -> list:
    """V17: todos os lançamentos do Financeiro ligados a uma nota - o do vínculo principal
    (tabela vinculos) + os extras da nota composta (tabela nota_composicao)."""
    return conn.execute(
        "SELECT f.* FROM financeiro f WHERE f.id IN ("
        "  SELECT lancamento_id FROM vinculos WHERE nota_id = ? AND lancamento_id IS NOT NULL"
        "  UNION SELECT lancamento_id FROM nota_composicao WHERE nota_id = ?"
        ") ORDER BY f.ano_referencia, f.mes_referencia",
        (nota_id, nota_id),
    ).fetchall()

def _nota_do_lancamento(conn, lancamento_id: str):
    """V17: id da nota onde o lançamento está (principal ou extra), ou None."""
    r = conn.execute("SELECT nota_id FROM vinculos WHERE lancamento_id = ? AND nota_id IS NOT NULL", (lancamento_id,)).fetchone()
    if r:
        return r[0]
    r = conn.execute("SELECT nota_id FROM nota_composicao WHERE lancamento_id = ?", (lancamento_id,)).fetchone()
    return r[0] if r else None

def _sincronizar_nota_pelos_lancamentos(conn, nota_id: str):
    """V17: nota composta - ela só vira recebida/cancelada quando TODOS os lançamentos
    dela estiverem assim; senão fica (ou volta) em aberto."""
    lancs = _lancamentos_da_nota(conn, nota_id)
    if not lancs:
        return
    classes = {_classificar_financeiro(l["status"]) for l in lancs}
    classe = classes.pop() if len(classes) == 1 else "aberto"
    datas = [l["data_recebimento"] for l in lancs if l["data_recebimento"]]
    _aplicar_classe_na_nota(conn, nota_id, classe, max(datas) if datas else "")

def _propagar_da_nota(conn, nota_id: str):
    """Mudou o status da NOTA: reflete no(s) lançamento(s). Com um lançamento só, é
    exatamente a regra antiga; com nota composta, vale pra todos."""
    vinculo = conn.execute("SELECT * FROM vinculos WHERE nota_id = ?", (nota_id,)).fetchone()
    lancs = _lancamentos_da_nota(conn, nota_id)
    if len(lancs) > 1:
        nota = conn.execute("SELECT * FROM notas_fiscais WHERE id = ?", (nota_id,)).fetchone()
        classe = _classificar_nota(nota["cancelada"], nota["data_recebimento"])
        for l in lancs:
            _aplicar_classe_no_financeiro(conn, l["id"], classe, nota["data_recebimento"])
    elif vinculo:
        _propagar_status_vinculo(conn, vinculo, origem="nota")

def _propagar_status_vinculo(conn, vinculo_row, origem: str):
    """origem: 'financeiro' | 'nota' - o lado que acabou de ser editado é sempre a fonte
    da verdade; empurra a classe (recebido/cancelado/aberto) pro outro lado, na MESMA
    transação (quem chama faz o commit). Nunca bloqueia a edição de origem - só roda
    depois que ela já foi aplicada. Não faz nada se o vínculo não ligar os dois lados."""
    if not vinculo_row["lancamento_id"] or not vinculo_row["nota_id"]:
        return
    financeiro = conn.execute("SELECT * FROM financeiro WHERE id = ?", (vinculo_row["lancamento_id"],)).fetchone()
    nota = conn.execute("SELECT * FROM notas_fiscais WHERE id = ?", (vinculo_row["nota_id"],)).fetchone()
    if not financeiro or not nota:
        return
    # V17: nota composta (vários lançamentos na mesma nota). Com UM lançamento só, segue
    # exatamente a regra antiga abaixo.
    lancamentos_da_nota = _lancamentos_da_nota(conn, nota["id"])
    if len(lancamentos_da_nota) > 1:
        if origem == "nota":
            # a nota é a fonte da verdade: reflete em TODOS os lançamentos dela
            classe = _classificar_nota(nota["cancelada"], nota["data_recebimento"])
            for lanc in lancamentos_da_nota:
                _aplicar_classe_no_financeiro(conn, lanc["id"], classe, nota["data_recebimento"])
        else:
            _sincronizar_nota_pelos_lancamentos(conn, nota["id"])
        return
    if origem == "financeiro":
        classe = _classificar_financeiro(financeiro["status"])
        _aplicar_classe_na_nota(conn, nota["id"], classe, financeiro["data_recebimento"])
    else:
        classe = _classificar_nota(nota["cancelada"], nota["data_recebimento"])
        _aplicar_classe_no_financeiro(conn, financeiro["id"], classe, nota["data_recebimento"])

def _desvincular(conn, vinculo_row):
    """Remove um vínculo e limpa os campos-espelho pra não ficarem stale - é isso que
    conserta o bug da Essy: ao excluir a nota, o financeiro deixa de mostrar
    nota_enviada=1/nota=<número antigo>/data_envio_nota=<data antiga> de um documento
    que não existe mais."""
    conn.execute("DELETE FROM vinculos WHERE id = ?", (vinculo_row["id"],))
    if vinculo_row["nota_id"]:
        conn.execute("UPDATE notas_fiscais SET financeiro_id = '' WHERE id = ?", (vinculo_row["nota_id"],))
    if vinculo_row["lancamento_id"] and vinculo_row["nota_id"]:
        conn.execute(
            "UPDATE financeiro SET nota_enviada = 0, nota = '', data_envio_nota = '' WHERE id = ?",
            (vinculo_row["lancamento_id"],),
        )

def _cascade_excluir_vinculos_de(conn, lancamento_id: Optional[str] = None, nota_id: Optional[str] = None, historico_id: Optional[str] = None):
    """Quando um lançamento, nota ou histórico é excluído de verdade, limpa só o
    lado correspondente da linha de `vinculos` que o referenciava - os outros dois
    lados do MESMO vínculo continuam vinculados (ex.: excluir o relatório vinculado
    não pode derrubar o vínculo nota<->lançamento que estava na mesma linha). Só
    apaga a linha inteira quando sobra menos de dois lados preenchidos (um vínculo
    com um lado só não liga nada, igual à regra de criação em _criar_vinculo_core).
    Antes desta correção,
    _desvincular() apagava a linha inteira em qualquer cascata, perdendo os outros
    vínculos junto (bug V14.1 - relatório vinculado sumia junto com a nota)."""
    condicoes, params = [], []
    if lancamento_id:
        condicoes.append("lancamento_id = ?")
        params.append(lancamento_id)
    if nota_id:
        condicoes.append("nota_id = ?")
        params.append(nota_id)
    if historico_id:
        condicoes.append("historico_id = ?")
        params.append(historico_id)
    if not condicoes:
        return
    rows = conn.execute(f"SELECT * FROM vinculos WHERE {' OR '.join(condicoes)}", params).fetchall()
    agora = _agora_utc().isoformat()
    for row in rows:
        rompe_lancamento = bool(lancamento_id and row["lancamento_id"] == lancamento_id)
        rompe_nota = bool(nota_id and row["nota_id"] == nota_id)
        rompe_historico = bool(historico_id and row["historico_id"] == historico_id)

        # Efeitos-espelho (nota_enviada/nota/data_envio_nota no financeiro,
        # financeiro_id na nota) só fazem sentido quando o ELO lançamento<->nota
        # está de fato sendo desfeito - excluir só o relatório vinculado não mexe
        # nisso.
        if (rompe_lancamento or rompe_nota) and row["lancamento_id"] and row["nota_id"]:
            conn.execute("UPDATE notas_fiscais SET financeiro_id = '' WHERE id = ?", (row["nota_id"],))
            conn.execute(
                "UPDATE financeiro SET nota_enviada = 0, nota = '', data_envio_nota = '' WHERE id = ?",
                (row["lancamento_id"],),
            )

        novo_lancamento = None if rompe_lancamento else row["lancamento_id"]
        novo_nota = None if rompe_nota else row["nota_id"]
        novo_historico = None if rompe_historico else row["historico_id"]
        lados_restantes = sum(1 for x in (novo_lancamento, novo_nota, novo_historico) if x)

        if lados_restantes < 2:
            conn.execute("DELETE FROM vinculos WHERE id = ?", (row["id"],))
        else:
            conn.execute(
                "UPDATE vinculos SET lancamento_id=?, nota_id=?, historico_id=?, atualizado_em=? WHERE id=?",
                (novo_lancamento, novo_nota, novo_historico, agora, row["id"]),
            )

def montar_dashboard_financeiro():
    """Monta os dados que alimentam o Dashboard (aba Principal). A partir da v87, o
    status de recebimento (recebida/aberta/vencida) é sempre o da PRÓPRIA nota fiscal
    (campos cancelada/data_recebimento/vencimento, já incluídos por row_nota_fiscal) -
    o Dashboard não cruza mais com o financeiro para calcular esses totais. O cruzamento
    com o financeiro aqui serve só para duas coisas que continuam sendo úteis: o cartão
    informativo 'sem nota emitida' e o mapa de vínculos usado pelo 'Visualizar' do
    histórico de pendências (NotaFiscal.tsx)."""
    conn = conectar_db()
    notas = conn.execute("SELECT * FROM notas_fiscais WHERE COALESCE(cancelada, 0) = 0").fetchall()
    financeiro_rows = conn.execute("SELECT * FROM financeiro").fetchall()
    vinculos_rows = conn.execute("SELECT * FROM vinculos").fetchall()
    composicao_rows = conn.execute("SELECT * FROM nota_composicao").fetchall()  # V17
    conn.close()

    financeiro_usados = set()
    notas_enriquecidas = []
    for n in notas:
        item = row_nota_fiscal(n)
        vinculo = next((v for v in vinculos_rows if v["nota_id"] == n["id"]), None)
        financeiro_id_resolvido = vinculo["lancamento_id"] if vinculo else None
        if financeiro_id_resolvido:
            financeiro_usados.add(financeiro_id_resolvido)
        # V17: nota composta - todos os lançamentos dela saem de "pendente de nota"
        ids_da_nota = [v["lancamento_id"] for v in vinculos_rows if v["nota_id"] == n["id"] and v["lancamento_id"]]
        ids_da_nota += [c["lancamento_id"] for c in composicao_rows if c["nota_id"] == n["id"] and c["lancamento_id"] not in ids_da_nota]
        financeiro_usados.update(ids_da_nota)
        item["financeiroIdResolvido"] = financeiro_id_resolvido
        item["financeiroIdsResolvidos"] = ids_da_nota
        notas_enriquecidas.append(item)

    # Um lançamento também pode estar vinculado direto a um Relatório/Histórico de PDFs
    # (vinculos.historico_id) em vez de a uma Nota Fiscal - alguns clientes são cobrados só
    # com relatório, sem nota fiscal formal nunca chegando a existir para eles. Sem isso,
    # esses lançamentos nunca sairiam da lista de "pendente de nota", mesmo já tendo o
    # relatório emitido/enviado e formalmente vinculado.
    for v in vinculos_rows:
        if v["historico_id"] and v["lancamento_id"]:
            financeiro_usados.add(v["lancamento_id"])

    # Notas já emitidas (recebidas ou não) mas sem vínculo formal na tabela `vinculos`
    # (ex.: vínculo nunca foi confirmado na tela) - sem isso, o lançamento correspondente
    # ficaria pra sempre na lista de "pendente de nota" mesmo já tendo nota emitida. O
    # propósito do aviso é "falta emitir a nota" - se a nota já existe (mesmo ainda não
    # recebida), esse propósito já foi cumprido, então não exige data_recebimento aqui.
    # Cobre também o caso de lançamento já com status='recebido' (baixa dada direto no
    # Financeiro) ou com nota_enviada=1 (campo legado gravável direto no lançamento, de
    # antes do sistema de vínculo existir - ainda usado pela tela do Financeiro). Mesmo
    # critério de match usado nas sugestões de vínculo (_buscar_candidatos): cliente
    # substring nos dois sentidos + valor ±R$0,01.
    ids_notas_ja_vinculadas = {v["nota_id"] for v in vinculos_rows if v["nota_id"]}
    notas_sem_vinculo = [n for n in notas if n["id"] not in ids_notas_ja_vinculadas]

    def _tem_nota_correspondente(f) -> bool:
        return any(
            _cliente_bate(f["cliente"], n["cliente"]) and abs((n["valor"] or 0) - (f["valor"] or 0)) < 0.01
            for n in notas_sem_vinculo
        )

    # Marcação manual de "nota enviada" (status='nota_enviada' OU o checkbox/data de envio)
    # e o campo "N°F" (número real ou "S/N") são dois campos digitados à mão, separados -
    # só contam como resolvido quando os DOIS estão preenchidos juntos. Um sozinho sem o
    # outro é sinal de esquecimento (marcou enviada mas não anotou o número, ou anotou o
    # número mas esqueceu de marcar como enviada) e deve continuar aparecendo como
    # pendente, funcionando como contra-checagem dos dois campos.
    def _nota_manualmente_resolvida(f) -> bool:
        marcado_enviada = (f["status"] or "") == "nota_enviada" or bool(f["nota_enviada"])
        tem_numero_ou_sn = bool((f["nota"] or "").strip())
        return marcado_enviada and tem_numero_ou_sn

    sem_nota_emitida = [
        row_financeiro(f) for f in financeiro_rows
        if f["id"] not in financeiro_usados
        and (f["status"] or "") != "nota_cancelada"
        and (f["status"] or "") != "recebido"
        and not _nota_manualmente_resolvida(f)
        and not _tem_nota_correspondente(f)
    ]

    vinculos_financeiro = {}
    for v in vinculos_rows:
        if not v["lancamento_id"]:
            continue
        entrada = vinculos_financeiro.setdefault(v["lancamento_id"], {})
        entrada["vinculoId"] = v["id"]  # pra tela poder desvincular só um lado
        if v["nota_id"]:
            entrada["notaId"] = v["nota_id"]
        if v["historico_id"]:
            entrada["historicoPdfId"] = v["historico_id"]
    for c in composicao_rows:  # V17: lançamento extra de nota composta também abre a nota
        vinculos_financeiro.setdefault(c["lancamento_id"], {}).setdefault("notaId", c["nota_id"])

    return notas_enriquecidas, sem_nota_emitida, vinculos_financeiro

# ===== DATABASE =====
def conectar_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

# ===== AUTENTICACAO: hash de senha, salt e token de sessao =====
# PBKDF2-HMAC-SHA256 (stdlib, sem dependencia nova) com salt por usuario.
_PBKDF2_ITERACOES = 260_000

def gerar_salt() -> str:
    return secrets.token_hex(16)

def hash_senha(senha: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", senha.encode("utf-8"), salt.encode("utf-8"), _PBKDF2_ITERACOES
    ).hex()

def verificar_senha(senha: str, salt: str, hash_armazenado: str) -> bool:
    return secrets.compare_digest(hash_senha(senha, salt), hash_armazenado)

def criar_token() -> str:
    return secrets.token_hex(32)

# Alfabeto sem caracteres ambiguos (sem 0/O, 1/I/L) pra facilitar anotar a mao.
_ALFABETO_CODIGO_MESTRE = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

def gerar_codigo_mestre_legivel() -> str:
    grupos = ["".join(secrets.choice(_ALFABETO_CODIGO_MESTRE) for _ in range(5)) for _ in range(3)]
    return "-".join(grupos)

def extrair_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    partes = authorization.split(" ", 1)
    if len(partes) == 2 and partes[0].lower() == "bearer":
        return partes[1].strip()
    return authorization.strip()

def init_db():
    conn = conectar_db()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS financeiro (
            id TEXT PRIMARY KEY,
            cliente TEXT NOT NULL,
            referencia TEXT,
            descricao TEXT,
            valor REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pendente',
            data_emissao TEXT,
            data_recebimento TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS equipe (
            id TEXT PRIMARY KEY,
            nome TEXT NOT NULL,
            funcao TEXT,
            telefone TEXT,
            admissao TEXT,
            ativo INTEGER NOT NULL DEFAULT 1,
            diaria REAL NOT NULL DEFAULT 0,
            comissao REAL NOT NULL DEFAULT 0,
            documentos TEXT,
            validade TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS historico_pdfs (
            id TEXT PRIMARY KEY,
            tipo TEXT NOT NULL,
            cliente TEXT NOT NULL,
            referencia TEXT,
            valor REAL DEFAULT 0,
            criado_em TEXT NOT NULL,
            arquivo_nome TEXT,
            tem_arquivo INTEGER NOT NULL DEFAULT 0,
            dados_json TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS notas_fiscais (
            id TEXT PRIMARY KEY,
            numero_nota TEXT,
            cliente TEXT,
            cnpj_tomador TEXT,
            mes_referencia INTEGER,
            ano_referencia INTEGER,
            data_emissao TEXT,
            vencimento TEXT,
            valor REAL DEFAULT 0,
            codigo_verificacao TEXT,
            arquivo_nome TEXT,
            arquivo_nome_original TEXT,
            criado_em TEXT NOT NULL,
            financeiro_id TEXT DEFAULT ''
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS vinculos (
            id TEXT PRIMARY KEY,
            lancamento_id TEXT,
            nota_id TEXT,
            historico_id TEXT,
            criado_em TEXT NOT NULL,
            atualizado_em TEXT NOT NULL,
            origem TEXT NOT NULL DEFAULT 'manual'
        )
    """)
    # ===== AUTENTICACAO: usuarios, sessoes e codigos mestre de recuperacao =====
    # Aditivo - o login antigo (frontend) continua funcionando normalmente
    # ate a Etapa 6, quando for migrado de vez.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS usuarios (
            id TEXT PRIMARY KEY,
            usuario TEXT NOT NULL UNIQUE,
            senha_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            perfil TEXT NOT NULL DEFAULT 'visualizacao',
            ativo INTEGER NOT NULL DEFAULT 1,
            criado_em TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sessoes (
            token TEXT PRIMARY KEY,
            usuario TEXT NOT NULL,
            perfil TEXT NOT NULL,
            criado_em TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS recuperacao_mestre (
            id TEXT PRIMARY KEY,
            codigo_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            usado INTEGER NOT NULL DEFAULT 0,
            criado_em TEXT NOT NULL,
            usado_em TEXT DEFAULT ''
        )
    """)

    cur.execute("CREATE INDEX IF NOT EXISTS idx_vinculos_lancamento ON vinculos(lancamento_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_vinculos_nota ON vinculos(nota_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_vinculos_historico ON vinculos(historico_id)")
    # Um objeto não pode estar em dois vínculos ao mesmo tempo - garantido no banco via
    # índice único parcial (só considera linhas onde a coluna não é NULL); a checagem em
    # Python (ver _criar_vinculo_core) existe pra devolver uma mensagem amigável antes
    # de bater nesse índice.
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_vinculos_lancamento ON vinculos(lancamento_id) WHERE lancamento_id IS NOT NULL")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_vinculos_nota ON vinculos(nota_id) WHERE nota_id IS NOT NULL")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_vinculos_historico ON vinculos(historico_id) WHERE historico_id IS NOT NULL")
    # ===== V17: nota composta (vários lançamentos/relatórios numa nota só) =====
    # Tabela NOVA e separada (migração só aditiva): o 1º lançamento da nota continua no
    # vínculo de sempre (tabela vinculos, que tem nota_id único); os lançamentos EXTRAS
    # da mesma nota ficam aqui. Cada lançamento só pode estar em uma nota.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS nota_composicao (
            id TEXT PRIMARY KEY,
            nota_id TEXT NOT NULL,
            lancamento_id TEXT NOT NULL,
            criado_em TEXT NOT NULL,
            origem TEXT NOT NULL DEFAULT 'composicao'
        )
    """)
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_nota_composicao_lanc ON nota_composicao(lancamento_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_nota_composicao_nota ON nota_composicao(nota_id)")

    # ===== MIGRAÇÃO: novas colunas do financeiro (Agenda de Cobrança completa) =====
    colunas_existentes = {row["name"] for row in cur.execute("PRAGMA table_info(financeiro)").fetchall()}
    novas_colunas = {
        "vencimento": "TEXT DEFAULT ''",
        "data_promessa_pagamento": "TEXT DEFAULT ''",
        "nota_enviada": "INTEGER DEFAULT 0",
        "data_envio_nota": "TEXT DEFAULT ''",
        "observacao": "TEXT DEFAULT ''",
        "nota": "TEXT DEFAULT ''",
        "mes_referencia": "INTEGER",
        "ano_referencia": "INTEGER",
    }
    for nome_coluna, definicao in novas_colunas.items():
        if nome_coluna not in colunas_existentes:
            cur.execute(f"ALTER TABLE financeiro ADD COLUMN {nome_coluna} {definicao}")

    # ===== MIGRAÇÃO: novas colunas do historico_pdfs (upload de PDFs antigos) =====
    colunas_hist = {row["name"] for row in cur.execute("PRAGMA table_info(historico_pdfs)").fetchall()}
    novas_colunas_hist = {
        "origem": "TEXT DEFAULT 'auto'",
        "data_documento": "TEXT DEFAULT ''",
        "arquivo_nome_original": "TEXT DEFAULT ''",
        "mes_referencia": "INTEGER",
        "ano_referencia": "INTEGER",
    }
    for nome_coluna, definicao in novas_colunas_hist.items():
        if nome_coluna not in colunas_hist:
            cur.execute(f"ALTER TABLE historico_pdfs ADD COLUMN {nome_coluna} {definicao}")

    # ===== MIGRAÇÃO: nota fiscal cancelada (registro fica, só sai dos totais) =====
    # ===== MIGRAÇÃO: status de recebimento da nota (fonte da verdade é a própria nota) =====
    colunas_notas = {row["name"] for row in cur.execute("PRAGMA table_info(notas_fiscais)").fetchall()}
    novas_colunas_notas = {
        "cancelada": "INTEGER DEFAULT 0",
        "data_recebimento": "TEXT DEFAULT ''",
        # ===== MIGRAÇÃO V10: registro de cobrança (só usado quando a nota NÃO tem vínculo com o Financeiro) =====
        "cobranca_status": "TEXT DEFAULT ''",
        "cobranca_data": "TEXT DEFAULT ''",
        "cobranca_obs": "TEXT DEFAULT ''",
        # ===== MIGRAÇÃO V16: padrão nacional (DANFSe v2.0). Só ADD COLUMN — notas antigas
        # ficam com '' e são tratadas como padrão Prefeitura SP na leitura. =====
        "padrao_nota": "TEXT DEFAULT ''",
        "chave_acesso": "TEXT DEFAULT ''",
        "codigo_tributacao": "TEXT DEFAULT ''",
        "competencia": "TEXT DEFAULT ''",
        "arquivo_sha256": "TEXT DEFAULT ''",
    }
    for nome_coluna, definicao in novas_colunas_notas.items():
        if nome_coluna not in colunas_notas:
            cur.execute(f"ALTER TABLE notas_fiscais ADD COLUMN {nome_coluna} {definicao}")

    conn.commit()

    # Preenche mes_referencia/ano_referencia de lançamentos antigos (uma vez só)
    pendentes_backfill = cur.execute(
        "SELECT id, referencia, data_emissao FROM financeiro WHERE mes_referencia IS NULL"
    ).fetchall()
    for row in pendentes_backfill:
        mes, ano = parse_mes_ano_referencia(row["referencia"], row["data_emissao"])
        cur.execute(
            "UPDATE financeiro SET mes_referencia = ?, ano_referencia = ? WHERE id = ?",
            (mes, ano, row["id"]),
        )
    conn.commit()

    # Preenche mes_referencia/ano_referencia do historico_pdfs (sem chutar: fica NULL
    # se não identificar mês+ano no texto de referência salvo).
    pendentes_hist = cur.execute(
        "SELECT id, referencia FROM historico_pdfs WHERE mes_referencia IS NULL"
    ).fetchall()
    for row in pendentes_hist:
        mes, ano = parse_mes_ano_sem_fallback(row["referencia"])
        cur.execute(
            "UPDATE historico_pdfs SET mes_referencia = ?, ano_referencia = ? WHERE id = ?",
            (mes, ano, row["id"]),
        )
    conn.commit()

    # ===== MIGRAÇÃO: backfill de vinculos a partir do link legado
    # notas_fiscais.financeiro_id (criado pelo antigo POST /notas-fiscais/{id}/vincular).
    # Roda em todo startup mas é idempotente (não insere duplicado). Usa uuid.uuid4()
    # diretamente em vez de gerar_id(), pois gerar_id() só é definida DEPOIS da chamada
    # a init_db() logo abaixo, e chamá-la aqui geraria NameError.
    ja_vinculadas = {
        row["nota_id"] for row in cur.execute(
            "SELECT nota_id FROM vinculos WHERE nota_id IS NOT NULL"
        ).fetchall()
    }
    notas_com_link_legado = cur.execute(
        "SELECT id, financeiro_id FROM notas_fiscais WHERE COALESCE(financeiro_id, '') != ''"
    ).fetchall()
    for nota_row in notas_com_link_legado:
        if nota_row["id"] in ja_vinculadas:
            continue
        financeiro_existe = cur.execute(
            "SELECT 1 FROM financeiro WHERE id = ?", (nota_row["financeiro_id"],)
        ).fetchone()
        if not financeiro_existe:
            continue  # ponteiro órfão pré-existente - não cria vínculo pra um financeiro que não existe mais
        lancamento_ja_vinculado = cur.execute(
            "SELECT 1 FROM vinculos WHERE lancamento_id = ?", (nota_row["financeiro_id"],)
        ).fetchone()
        if lancamento_ja_vinculado:
            continue  # anomalia pré-existente (2 notas apontando pro mesmo financeiro_id) - deixa pra reconciliação manual via UI
        agora = _agora_utc().isoformat()
        cur.execute(
            "INSERT INTO vinculos (id, lancamento_id, nota_id, historico_id, criado_em, atualizado_em, origem) "
            "VALUES (?, ?, ?, NULL, ?, ?, 'manual')",
            (str(uuid.uuid4()), nota_row["financeiro_id"], nota_row["id"], agora, agora),
        )
    conn.commit()

    # ===== SEMEADURA: cria o admin "lucas" so na primeira vez (tabela usuarios vazia) =====
    total_usuarios = cur.execute("SELECT COUNT(*) AS n FROM usuarios").fetchone()["n"]
    if total_usuarios == 0:
        senha_gerada = secrets.token_urlsafe(12)
        salt = gerar_salt()
        cur.execute(
            "INSERT INTO usuarios (id, usuario, senha_hash, salt, perfil, ativo, criado_em) "
            "VALUES (?, ?, ?, ?, ?, 1, ?)",
            (str(uuid.uuid4()), "lucas", hash_senha(senha_gerada, salt), salt, "admin", _agora_utc().isoformat()),
        )
        conn.commit()
        print("=" * 60)
        print("ADMIN CRIADO (anote agora, isso so aparece uma vez):")
        print("  usuario: lucas")
        print(f"  senha:   {senha_gerada}")
        print("=" * 60)

    # ===== SEMEADURA: gera os codigos mestre de recuperacao do admin (so na primeira vez) =====
    total_codigos = cur.execute("SELECT COUNT(*) AS n FROM recuperacao_mestre").fetchone()["n"]
    if total_codigos == 0:
        codigos_gerados = [gerar_codigo_mestre_legivel() for _ in range(8)]
        agora_codigo = _agora_utc().isoformat()
        for codigo in codigos_gerados:
            salt_codigo = gerar_salt()
            cur.execute(
                "INSERT INTO recuperacao_mestre (id, codigo_hash, salt, usado, criado_em, usado_em) "
                "VALUES (?, ?, ?, 0, ?, '')",
                (str(uuid.uuid4()), hash_senha(codigo, salt_codigo), salt_codigo, agora_codigo),
            )
        conn.commit()
        print("=" * 60)
        print("CODIGOS MESTRE DE RECUPERACAO DO ADMIN (anote AGORA, cada um so pode ser usado UMA vez,")
        print("isso so aparece nesse startup - guarde num lugar seguro, fora do git):")
        for codigo in codigos_gerados:
            print(f"  {codigo}")
        print("=" * 60)

    conn.close()

init_db()

# ===== ROTAS DE AUTENTICACAO (novas, nao substituem o login antigo ainda) =====
class LoginPayload(BaseModel):
    usuario: str
    senha: str

@app.post("/auth/login")
def auth_login(payload: LoginPayload):
    conn = conectar_db()
    cur = conn.cursor()
    linha = cur.execute(
        "SELECT * FROM usuarios WHERE usuario = ? AND ativo = 1", (payload.usuario,)
    ).fetchone()
    if not linha or not verificar_senha(payload.senha, linha["salt"], linha["senha_hash"]):
        conn.close()
        raise HTTPException(status_code=401, detail="Usuario ou senha invalidos")

    token = criar_token()
    cur.execute(
        "INSERT INTO sessoes (token, usuario, perfil, criado_em) VALUES (?, ?, ?, ?)",
        (token, linha["usuario"], linha["perfil"], _agora_utc().isoformat()),
    )
    conn.commit()
    conn.close()
    return {"token": token, "usuario": linha["usuario"], "perfil": linha["perfil"]}

@app.post("/auth/logout")
def auth_logout(authorization: Optional[str] = Header(None)):
    token = extrair_token(authorization)
    if token:
        conn = conectar_db()
        conn.execute("DELETE FROM sessoes WHERE token = ?", (token,))
        conn.commit()
        conn.close()
    return {"ok": True}

@app.get("/auth/me")
def auth_me(authorization: Optional[str] = Header(None)):
    token = extrair_token(authorization)
    if not token:
        raise HTTPException(status_code=401, detail="Nao autenticado")
    conn = conectar_db()
    linha = conn.execute(
        "SELECT usuario, perfil FROM sessoes WHERE token = ?", (token,)
    ).fetchone()
    conn.close()
    if not linha:
        raise HTTPException(status_code=401, detail="Sessao invalida ou expirada")
    return {"usuario": linha["usuario"], "perfil": linha["perfil"]}

class RecuperarAdminPayload(BaseModel):
    usuario: str
    codigo_mestre: str
    nova_senha: str

@app.post("/auth/recuperar-admin")
def auth_recuperar_admin(payload: RecuperarAdminPayload):
    if len(payload.nova_senha) < 8:
        raise HTTPException(status_code=400, detail="A nova senha precisa ter pelo menos 8 caracteres")

    conn = conectar_db()
    cur = conn.cursor()
    admin_row = cur.execute(
        "SELECT * FROM usuarios WHERE usuario = ? AND perfil = 'admin' AND ativo = 1",
        (payload.usuario,),
    ).fetchone()
    if not admin_row:
        conn.close()
        raise HTTPException(status_code=404, detail="Usuario admin nao encontrado")

    codigo_valido = None
    for linha_codigo in cur.execute("SELECT * FROM recuperacao_mestre WHERE usado = 0").fetchall():
        if verificar_senha(payload.codigo_mestre.strip(), linha_codigo["salt"], linha_codigo["codigo_hash"]):
            codigo_valido = linha_codigo
            break
    if not codigo_valido:
        conn.close()
        raise HTTPException(status_code=401, detail="Codigo mestre invalido ou ja usado")

    novo_salt = gerar_salt()
    cur.execute(
        "UPDATE usuarios SET senha_hash = ?, salt = ? WHERE id = ?",
        (hash_senha(payload.nova_senha, novo_salt), novo_salt, admin_row["id"]),
    )
    cur.execute(
        "UPDATE recuperacao_mestre SET usado = 1, usado_em = ? WHERE id = ?",
        (_agora_utc().isoformat(), codigo_valido["id"]),
    )
    cur.execute("DELETE FROM sessoes WHERE usuario = ?", (admin_row["usuario"],))
    conn.commit()
    conn.close()
    return {"ok": True}

# ===== DEPENDENCIAS DE AUTENTICACAO: usar como Depends() nas rotas sensiveis =====
def obter_sessao(authorization: Optional[str] = Header(None)) -> dict:
    token = extrair_token(authorization)
    if not token:
        raise HTTPException(status_code=401, detail="Nao autenticado")
    conn = conectar_db()
    linha = conn.execute(
        "SELECT usuario, perfil FROM sessoes WHERE token = ?", (token,)
    ).fetchone()
    conn.close()
    if not linha:
        raise HTTPException(status_code=401, detail="Sessao invalida ou expirada")
    return {"usuario": linha["usuario"], "perfil": linha["perfil"]}

def exigir_admin(sessao: dict = Depends(obter_sessao)) -> dict:
    if sessao["perfil"] != "admin":
        raise HTTPException(status_code=403, detail="Acao permitida apenas para o admin")
    return sessao

# ===== GESTAO DE USUARIOS (admin) =====
class CriarUsuarioPayload(BaseModel):
    usuario: str
    senha: str
    perfil: str = "visualizacao"

class RedefinirSenhaPayload(BaseModel):
    nova_senha: str

class TrocarSenhaPayload(BaseModel):
    senha_atual: str
    nova_senha: str

@app.get("/usuarios")
def listar_usuarios(sessao: dict = Depends(exigir_admin)):
    conn = conectar_db()
    rows = conn.execute(
        "SELECT id, usuario, perfil, ativo, criado_em FROM usuarios ORDER BY criado_em ASC"
    ).fetchall()
    conn.close()
    return {"status": "ok", "usuarios": [dict(r) for r in rows]}

@app.post("/usuarios")
def criar_usuario(payload: CriarUsuarioPayload, sessao: dict = Depends(exigir_admin)):
    usuario_norm = payload.usuario.strip().lower()
    if not usuario_norm:
        raise HTTPException(status_code=400, detail="Usuario invalido")
    if payload.perfil not in ("admin", "visualizacao"):
        raise HTTPException(status_code=400, detail="Perfil invalido (use admin ou visualizacao)")
    if len(payload.senha) < 8:
        raise HTTPException(status_code=400, detail="A senha precisa ter pelo menos 8 caracteres")

    conn = conectar_db()
    cur = conn.cursor()
    if cur.execute("SELECT 1 FROM usuarios WHERE usuario = ?", (usuario_norm,)).fetchone():
        conn.close()
        raise HTTPException(status_code=409, detail="Esse nome de usuario ja existe")

    salt = gerar_salt()
    cur.execute(
        "INSERT INTO usuarios (id, usuario, senha_hash, salt, perfil, ativo, criado_em) "
        "VALUES (?, ?, ?, ?, ?, 1, ?)",
        (str(uuid.uuid4()), usuario_norm, hash_senha(payload.senha, salt), salt, payload.perfil, _agora_utc().isoformat()),
    )
    conn.commit()
    conn.close()
    return {"status": "ok", "usuario": usuario_norm}

@app.delete("/usuarios/{usuario_id}")
def excluir_usuario(usuario_id: str, sessao: dict = Depends(exigir_admin)):
    conn = conectar_db()
    cur = conn.cursor()
    alvo = cur.execute("SELECT * FROM usuarios WHERE id = ?", (usuario_id,)).fetchone()
    if not alvo:
        conn.close()
        raise HTTPException(status_code=404, detail="Usuario nao encontrado")
    if alvo["perfil"] == "admin":
        total_admins = cur.execute(
            "SELECT COUNT(*) AS n FROM usuarios WHERE perfil = 'admin' AND ativo = 1"
        ).fetchone()["n"]
        if total_admins <= 1:
            conn.close()
            raise HTTPException(status_code=400, detail="Nao e possivel excluir o unico admin do sistema")
    cur.execute("DELETE FROM usuarios WHERE id = ?", (usuario_id,))
    cur.execute("DELETE FROM sessoes WHERE usuario = ?", (alvo["usuario"],))
    conn.commit()
    conn.close()
    return {"status": "ok", "id": usuario_id}

@app.patch("/usuarios/{usuario_id}/senha")
def redefinir_senha_usuario(usuario_id: str, payload: RedefinirSenhaPayload, sessao: dict = Depends(exigir_admin)):
    if len(payload.nova_senha) < 8:
        raise HTTPException(status_code=400, detail="A nova senha precisa ter pelo menos 8 caracteres")
    conn = conectar_db()
    cur = conn.cursor()
    alvo = cur.execute("SELECT * FROM usuarios WHERE id = ?", (usuario_id,)).fetchone()
    if not alvo:
        conn.close()
        raise HTTPException(status_code=404, detail="Usuario nao encontrado")
    novo_salt = gerar_salt()
    cur.execute(
        "UPDATE usuarios SET senha_hash = ?, salt = ? WHERE id = ?",
        (hash_senha(payload.nova_senha, novo_salt), novo_salt, usuario_id),
    )
    cur.execute("DELETE FROM sessoes WHERE usuario = ?", (alvo["usuario"],))
    conn.commit()
    conn.close()
    return {"status": "ok"}

@app.post("/auth/trocar-senha")
def trocar_propria_senha(payload: TrocarSenhaPayload, sessao: dict = Depends(obter_sessao)):
    if len(payload.nova_senha) < 8:
        raise HTTPException(status_code=400, detail="A nova senha precisa ter pelo menos 8 caracteres")
    conn = conectar_db()
    cur = conn.cursor()
    linha = cur.execute("SELECT * FROM usuarios WHERE usuario = ?", (sessao["usuario"],)).fetchone()
    if not linha or not verificar_senha(payload.senha_atual, linha["salt"], linha["senha_hash"]):
        conn.close()
        raise HTTPException(status_code=401, detail="Senha atual incorreta")
    novo_salt = gerar_salt()
    cur.execute(
        "UPDATE usuarios SET senha_hash = ?, salt = ? WHERE id = ?",
        (hash_senha(payload.nova_senha, novo_salt), novo_salt, linha["id"]),
    )
    conn.commit()
    conn.close()
    return {"status": "ok"}

class FinanceiroPayload(BaseModel):
    id: Optional[str] = None
    cliente: str
    referencia: str = ""
    descricao: str = ""
    valor: float = 0
    status: str = "pendente"
    dataEmissao: str = ""
    dataRecebimento: str = ""
    vencimento: str = ""
    dataPromessaPagamento: str = ""
    notaEnviada: bool = False
    dataEnvioNota: str = ""
    observacao: str = ""
    nota: str = ""
    mesReferencia: Optional[int] = None
    anoReferencia: Optional[int] = None
    historicoId: Optional[str] = None  # opcional: quando informado, também cria/atualiza
                                        # um vínculo com esse registro do histórico de PDFs

class HistoricoPdfPayload(BaseModel):
    id: Optional[str] = None
    tipo: str
    cliente: str
    referencia: str = ""
    valor: float = 0
    dados: Optional[dict] = None

class HistoricoPdfEditPayload(BaseModel):
    cliente: Optional[str] = None
    tipo: Optional[str] = None
    referencia: Optional[str] = None
    valor: Optional[float] = None
    dataDocumento: Optional[str] = None

class NotaFiscalEditPayload(BaseModel):
    numeroNota: Optional[str] = None
    cliente: Optional[str] = None
    cnpjTomador: Optional[str] = None
    mesReferencia: Optional[int] = None
    anoReferencia: Optional[int] = None
    dataEmissao: Optional[str] = None
    vencimento: Optional[str] = None
    valor: Optional[float] = None
    codigoVerificacao: Optional[str] = None
    cancelada: Optional[bool] = None
    dataRecebimento: Optional[str] = None

class MarcarRecebidasPayload(BaseModel):
    ids: List[str]
    dataRecebimento: str

class CobrancaPayload(BaseModel):
    # Registro de cobrança de uma nota SEM vínculo com o Financeiro (V10).
    # status == "" limpa os 3 campos (desfazer). status em {"cobrado", "prometeu_pagar", "negociacao"}.
    status: Optional[str] = None
    data: Optional[str] = None
    obs: Optional[str] = None

class VincularFinanceiroPayload(BaseModel):
    financeiroId: str

class VinculoCreatePayload(BaseModel):
    lancamentoId: Optional[str] = None
    notaId: Optional[str] = None
    historicoId: Optional[str] = None
    origem: str = "manual"
    resolverConflito: Optional[str] = None  # "financeiro" | "nota" - só no reenvio após um 409
    # V17: True = acrescenta este lançamento a uma nota que já tem outro(s) lançamento(s)
    # ("nota composta": vários relatórios/lançamentos numa nota só). False = regra antiga.
    adicionarANota: bool = False

class EquipePayload(BaseModel):
    id: Optional[str] = None
    nome: str
    funcao: str = ""
    telefone: str = ""
    admissao: str = ""
    ativo: bool = True
    diaria: float = 0
    comissao: float = 0
    documentos: str = ""
    validade: str = ""

def gerar_id():
    return str(uuid.uuid4())

def row_financeiro(row):
    chaves = row.keys()
    return {
        "id": row["id"],
        "cliente": row["cliente"],
        "referencia": row["referencia"] or "",
        "descricao": row["descricao"] or "",
        "valor": row["valor"] or 0,
        "status": row["status"] or "pendente",
        "dataEmissao": row["data_emissao"] or "",
        "dataRecebimento": row["data_recebimento"] or "",
        "vencimento": (row["vencimento"] if "vencimento" in chaves else "") or "",
        "dataPromessaPagamento": (row["data_promessa_pagamento"] if "data_promessa_pagamento" in chaves else "") or "",
        "notaEnviada": bool(row["nota_enviada"]) if "nota_enviada" in chaves and row["nota_enviada"] is not None else False,
        "dataEnvioNota": (row["data_envio_nota"] if "data_envio_nota" in chaves else "") or "",
        "observacao": (row["observacao"] if "observacao" in chaves else "") or "",
        "nota": (row["nota"] if "nota" in chaves else "") or "",
        "mesReferencia": row["mes_referencia"] if "mes_referencia" in chaves else None,
        "anoReferencia": row["ano_referencia"] if "ano_referencia" in chaves else None,
    }

def row_historico_resumo(row):
    chaves = row.keys()
    return {
        "id": row["id"],
        "tipo": row["tipo"],
        "cliente": row["cliente"],
        "referencia": row["referencia"] or "",
        "valor": row["valor"] or 0,
        "criadoEm": row["criado_em"],
        "temArquivo": bool(row["tem_arquivo"]),
        "temDados": bool(row["dados_json"]),
        "origem": (row["origem"] if "origem" in chaves else "auto") or "auto",
        "dataDocumento": (row["data_documento"] if "data_documento" in chaves else "") or "",
        "arquivoNomeOriginal": (row["arquivo_nome_original"] if "arquivo_nome_original" in chaves else "") or "",
        "mesReferencia": (row["mes_referencia"] if "mes_referencia" in chaves else None),
        "anoReferencia": (row["ano_referencia"] if "ano_referencia" in chaves else None),
    }

def row_nota_fiscal(row):
    chaves = row.keys()
    return {
        "id": row["id"],
        "numeroNota": row["numero_nota"] or "",
        "cliente": row["cliente"] or "",
        "cnpjTomador": row["cnpj_tomador"] or "",
        "mesReferencia": row["mes_referencia"],
        "anoReferencia": row["ano_referencia"],
        "dataEmissao": row["data_emissao"] or "",
        "vencimento": row["vencimento"] or "",
        "valor": row["valor"] or 0,
        "codigoVerificacao": row["codigo_verificacao"] or "",
        "arquivoNomeOriginal": row["arquivo_nome_original"] or "",
        "temArquivo": bool(row["arquivo_nome"]),
        "criadoEm": row["criado_em"],
        "financeiroId": row["financeiro_id"] or "",
        "cancelada": bool(row["cancelada"]) if "cancelada" in chaves and row["cancelada"] is not None else False,
        "dataRecebimento": (row["data_recebimento"] if "data_recebimento" in chaves else "") or "",
        "cobrancaStatus": (row["cobranca_status"] if "cobranca_status" in chaves else "") or "",
        "cobrancaData": (row["cobranca_data"] if "cobranca_data" in chaves else "") or "",
        "cobrancaObs": (row["cobranca_obs"] if "cobranca_obs" in chaves else "") or "",
        "padraoNota": ((row["padrao_nota"] if "padrao_nota" in chaves else "") or PADRAO_SP),
        "chaveAcesso": (row["chave_acesso"] if "chave_acesso" in chaves else "") or "",
        "codigoTributacao": (row["codigo_tributacao"] if "codigo_tributacao" in chaves else "") or "",
        "competencia": (row["competencia"] if "competencia" in chaves else "") or "",
    }

def row_vinculo(row):
    return {
        "id": row["id"],
        "lancamentoId": row["lancamento_id"],
        "notaId": row["nota_id"],
        "historicoId": row["historico_id"],
        "criadoEm": row["criado_em"],
        "atualizadoEm": row["atualizado_em"],
        "origem": row["origem"],
    }

def row_equipe(row):
    return {
        "id": row["id"],
        "nome": row["nome"],
        "funcao": row["funcao"] or "",
        "telefone": row["telefone"] or "",
        "admissao": row["admissao"] or "",
        "ativo": bool(row["ativo"]),
        "diaria": row["diaria"] or 0,
        "comissao": row["comissao"] or 0,
        "documentos": row["documentos"] or "",
        "validade": row["validade"] or "",
    }

# ===== API ROUTES =====
@app.get("/health")
def health():
    return {"status": "ok"}

@app.get("/empresas")
def listar_empresas(sessao: dict = Depends(obter_sessao)):
    empresas = carregar_empresas()
    return {
        "status": "ok",
        "empresas": [{"id": chave, **dados} for chave, dados in empresas.items()]
    }

@app.get("/empresas/{empresa_id}")
def obter_empresa_api(empresa_id: str, sessao: dict = Depends(obter_sessao)):
    empresas = carregar_empresas()
    if empresa_id not in empresas:
        return {"status": "erro", "erro": "Empresa não encontrada"}
    return {"status": "ok", "id": empresa_id, "empresa": empresas[empresa_id]}

@app.post("/empresas")
def salvar_empresa_api(payload: EmpresaPayload, sessao: dict = Depends(exigir_admin)):
    empresas = carregar_empresas()
    empresa_id = (payload.id or gerar_id_empresa(payload.nome)).lower().strip()
    empresa_id = re.sub(r"[^a-z0-9_]+", "_", empresa_id).strip("_")
    dados = payload.dict()
    dados.pop("id", None)
    dados["diaria_normal"] = dados.get("diaria_diurna", 0)
    empresas[empresa_id] = dados
    salvar_empresas(empresas)
    return {"status": "ok", "id": empresa_id, "empresa": dados, "mensagem": "Empresa salva com sucesso"}

@app.delete("/empresas/{empresa_id}")
def excluir_empresa_api(empresa_id: str, sessao: dict = Depends(exigir_admin)):
    empresas = carregar_empresas()
    if empresa_id not in empresas:
        return {"status": "erro", "erro": "Empresa não encontrada"}
    if empresa_id == "geoambiental":
        return {"status": "erro", "erro": "A empresa padrão não pode ser excluída"}
    removida = empresas.pop(empresa_id)
    salvar_empresas(empresas)
    return {"status": "ok", "id": empresa_id, "empresa": removida, "mensagem": "Empresa excluída com sucesso"}

@app.get("/financeiro")
def listar_financeiro(sessao: dict = Depends(obter_sessao)):
    conn = conectar_db()
    rows = conn.execute("SELECT * FROM financeiro ORDER BY data_emissao DESC, rowid DESC").fetchall()
    conn.close()
    return {"status": "ok", "lancamentos": [row_financeiro(r) for r in rows]}

def montar_recebidos_sem_nota():
    """V19: lançamentos do Financeiro marcados como Recebido que NÃO têm nota fiscal no app
    (ex.: cliente cobrado só com relatório). Entram no 'Recebido (caixa)' do Dashboard.
    Ficam de fora os ligados a uma nota (vínculo ou nota composta) e os que batem com uma
    nota sem vínculo (mesmo cliente e valor) — esses já contam pela própria nota."""
    conn = conectar_db()
    notas = conn.execute("SELECT * FROM notas_fiscais WHERE COALESCE(cancelada, 0) = 0").fetchall()
    financeiro_rows = conn.execute("SELECT * FROM financeiro WHERE status = 'recebido'").fetchall()
    vinculos_rows = conn.execute("SELECT * FROM vinculos").fetchall()
    composicao_rows = conn.execute("SELECT * FROM nota_composicao").fetchall()
    conn.close()
    ligados_nota = {v["lancamento_id"] for v in vinculos_rows if v["nota_id"] and v["lancamento_id"]}
    ligados_nota |= {c["lancamento_id"] for c in composicao_rows if c["lancamento_id"]}
    notas_vinculadas = {v["nota_id"] for v in vinculos_rows if v["nota_id"]}
    notas_sem_vinculo = [n for n in notas if n["id"] not in notas_vinculadas]
    itens = []
    for f in financeiro_rows:
        if f["id"] in ligados_nota:
            continue
        if any(_cliente_bate(f["cliente"], n["cliente"]) and abs((n["valor"] or 0) - (f["valor"] or 0)) < 0.01
               for n in notas_sem_vinculo):
            continue
        itens.append(row_financeiro(f))
    return itens

@app.get("/dashboard/financeiro-notas")
def dashboard_financeiro_notas(sessao: dict = Depends(obter_sessao)):
    notas, sem_nota_emitida, vinculos_financeiro = montar_dashboard_financeiro()
    return {"status": "ok", "notas": notas, "semNotaEmitida": sem_nota_emitida, "vinculosFinanceiro": vinculos_financeiro,
            "recebidosSemNota": montar_recebidos_sem_nota()}

@app.get("/vinculos")
def listar_vinculos(cliente: Optional[str] = None, mes: Optional[int] = None, ano: Optional[int] = None, sessao: dict = Depends(obter_sessao)):
    conn = conectar_db()
    rows = conn.execute("SELECT * FROM vinculos ORDER BY atualizado_em DESC").fetchall()
    financeiro_map = {r["id"]: r for r in conn.execute("SELECT * FROM financeiro").fetchall()}
    nota_map = {r["id"]: r for r in conn.execute("SELECT * FROM notas_fiscais").fetchall()}
    historico_map = {r["id"]: r for r in conn.execute("SELECT * FROM historico_pdfs").fetchall()}
    conn.close()

    itens = []
    for v in rows:
        lanc = financeiro_map.get(v["lancamento_id"]) if v["lancamento_id"] else None
        nota = nota_map.get(v["nota_id"]) if v["nota_id"] else None
        hist = historico_map.get(v["historico_id"]) if v["historico_id"] else None
        item = row_vinculo(v)
        item["lancamento"] = row_financeiro(lanc) if lanc else None
        item["nota"] = row_nota_fiscal(nota) if nota else None
        item["historico"] = row_historico_resumo(hist) if hist else None
        itens.append(item)

    if cliente:
        c = cliente.strip().lower()
        itens = [
            it for it in itens
            if any(c in (obj["cliente"] or "").lower() for obj in (it["lancamento"], it["nota"], it["historico"]) if obj)
        ]
    if mes and ano:
        itens = [
            it for it in itens
            if any(
                obj.get("mesReferencia") == mes and obj.get("anoReferencia") == ano
                for obj in (it["lancamento"], it["nota"], it["historico"]) if obj
            )
        ]

    return {"status": "ok", "vinculos": itens}

_TABELA_POR_TIPO = {
    "financeiro": ("financeiro", "lancamento_id", row_financeiro),
    "nota": ("notas_fiscais", "nota_id", row_nota_fiscal),
    "historico": ("historico_pdfs", "historico_id", row_historico_resumo),
}

@app.get("/vinculos/sugestoes")
def sugestoes_vinculos(tipo: str, id: str, sessao: dict = Depends(obter_sessao)):
    if tipo not in _TABELA_POR_TIPO:
        return {"status": "erro", "erro": "tipo inválido (use financeiro, nota ou historico)"}
    tabela_origem, _, _ = _TABELA_POR_TIPO[tipo]
    conn = conectar_db()
    origem = conn.execute(f"SELECT * FROM {tabela_origem} WHERE id = ?", (id,)).fetchone()
    if not origem:
        conn.close()
        return {"status": "erro", "erro": "Registro não encontrado"}

    resultado = {"status": "ok"}
    for chave, (tabela_alvo, coluna_alvo, row_fn) in _TABELA_POR_TIPO.items():
        if tabela_alvo == tabela_origem:
            continue
        candidatos = _buscar_candidatos(
            conn, tabela_alvo, coluna_alvo,
            origem["cliente"], origem["valor"], origem["mes_referencia"], origem["ano_referencia"],
        )
        resultado[f"candidatos{chave.capitalize()}"] = [row_fn(c) for c in candidatos[:10]]
    conn.close()
    return resultado

def _brl(v: float) -> str:
    return "R$ " + f"{float(v or 0):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")

def _soma_lancamentos(lancs) -> float:
    return round(sum(float(l["valor"] or 0) for l in lancs), 2)

def _adicionar_lancamento_a_nota(conn, lanc, nota, hist, payload):
    """V17 - nota composta. Devolve o resultado (e fecha a conexão), ou None quando a nota
    ainda não tem nenhum lançamento (aí o chamador segue a regra antiga de 1º vínculo).
    Regras: mesmo cliente; lançamento não pode estar em outra nota; a soma dos
    lançamentos nunca passa do valor da nota (bloqueia com 409). O relatório que já
    estava ligado ao lançamento continua ligado a ele (não é mexido)."""
    if not _cliente_bate(lanc["cliente"], nota["cliente"]):
        conn.close()
        raise HTTPException(status_code=409, detail=f"O lançamento é de outro cliente ({lanc['cliente']}) — não pode entrar na nota de {nota['cliente']}.")

    nota_atual = _nota_do_lancamento(conn, lanc["id"])
    if nota_atual:
        conn.close()
        if nota_atual == nota["id"]:
            return {"status": "ok", "jaEstava": True}
        raise HTTPException(status_code=409, detail="Esse lançamento já está ligado a outra nota fiscal.")

    atuais = _lancamentos_da_nota(conn, nota["id"])
    soma_nova = round(_soma_lancamentos(atuais) + float(lanc["valor"] or 0), 2)
    valor_nota = round(float(nota["valor"] or 0), 2)
    if soma_nova > valor_nota + 0.01:
        conn.close()
        raise HTTPException(status_code=409, detail=(
            f"A soma dos lançamentos ({_brl(soma_nova)}) passaria do valor da nota ({_brl(valor_nota)}). Nada foi gravado."
        ))
    if not atuais:
        return None

    agora = _agora_utc().isoformat()
    conn.execute(
        "INSERT INTO nota_composicao (id, nota_id, lancamento_id, criado_em, origem) VALUES (?, ?, ?, ?, ?)",
        (str(uuid.uuid4()), nota["id"], lanc["id"], agora, payload.origem or "composicao"),
    )
    conn.execute(
        "UPDATE financeiro SET nota_enviada = 1, nota = ?, data_envio_nota = ? WHERE id = ?",
        (nota["numero_nota"], nota["data_emissao"] or _hoje_br(), lanc["id"]),
    )
    # status: se a nota já está recebida/cancelada, o lançamento novo acompanha a nota
    classe_n = _classificar_nota(nota["cancelada"], nota["data_recebimento"])
    if classe_n != "aberto":
        _aplicar_classe_no_financeiro(conn, lanc["id"], classe_n, nota["data_recebimento"])
    conn.commit()
    conn.close()
    return {"status": "ok", "somaNota": soma_nova, "valorNota": valor_nota}

def _composicao_nota(conn, nota) -> dict:
    atuais = _lancamentos_da_nota(conn, nota["id"])
    soma = _soma_lancamentos(atuais)
    valor = round(float(nota["valor"] or 0), 2)
    return {
        "valorNota": valor,
        "soma": soma,
        "falta": round(max(valor - soma, 0), 2),
        "excedente": round(max(soma - valor, 0), 2),
        "itens": [row_financeiro(l) for l in atuais],
    }

@app.get("/notas-fiscais/{item_id}/composicao")
def composicao_nota_fiscal(item_id: str, sessao: dict = Depends(obter_sessao)):
    """V17: lançamentos já ligados à nota + candidatos (mesmo cliente, sem nota, que cabem
    no valor que falta) + uma combinação que fecha o valor exato, quando existir."""
    conn = conectar_db()
    nota = conn.execute("SELECT * FROM notas_fiscais WHERE id = ?", (item_id,)).fetchone()
    if not nota:
        conn.close()
        raise HTTPException(status_code=404, detail="Nota fiscal não encontrada")
    comp = _composicao_nota(conn, nota)
    com_nota = {r[0] for r in conn.execute(
        "SELECT lancamento_id FROM vinculos WHERE nota_id IS NOT NULL AND lancamento_id IS NOT NULL "
        "UNION SELECT lancamento_id FROM nota_composicao"
    ).fetchall()}
    candidatos = [
        f for f in conn.execute("SELECT * FROM financeiro").fetchall()
        if f["id"] not in com_nota
        and (f["status"] or "") != "nota_cancelada"
        and float(f["valor"] or 0) > 0
        and float(f["valor"] or 0) <= comp["falta"] + 0.01
        and _cliente_bate(f["cliente"], nota["cliente"])
    ]
    candidatos.sort(key=lambda f: ((f["ano_referencia"] or 0), (f["mes_referencia"] or 0)))
    conn.close()

    # combinação que fecha exatamente o que falta (poucos itens primeiro)
    from itertools import combinations
    combinacao = []
    if comp["falta"] > 0 and candidatos:
        pool = candidatos[:14]
        for tam in range(1, min(6, len(pool)) + 1):
            for combo in combinations(pool, tam):
                if abs(sum(float(c["valor"] or 0) for c in combo) - comp["falta"]) < 0.01:
                    combinacao = [c["id"] for c in combo]
                    break
            if combinacao:
                break
    return {"status": "ok", **comp, "candidatos": [row_financeiro(c) for c in candidatos], "combinacaoSugerida": combinacao}

def _criar_vinculo_core(payload: VinculoCreatePayload) -> dict:
    ids_informados = [x for x in (payload.lancamentoId, payload.notaId, payload.historicoId) if x]
    if len(ids_informados) < 2:
        return {"status": "erro", "erro": "Informe ao menos dois registros para vincular."}

    conn = conectar_db()
    lanc = conn.execute("SELECT * FROM financeiro WHERE id=?", (payload.lancamentoId,)).fetchone() if payload.lancamentoId else None
    nota = conn.execute("SELECT * FROM notas_fiscais WHERE id=?", (payload.notaId,)).fetchone() if payload.notaId else None
    hist = conn.execute("SELECT * FROM historico_pdfs WHERE id=?", (payload.historicoId,)).fetchone() if payload.historicoId else None
    if payload.lancamentoId and not lanc:
        conn.close()
        return {"status": "erro", "erro": "Lançamento não encontrado"}
    if payload.notaId and not nota:
        conn.close()
        return {"status": "erro", "erro": "Nota fiscal não encontrada"}
    if payload.historicoId and not hist:
        conn.close()
        return {"status": "erro", "erro": "Registro do histórico não encontrado"}

    # V17: um lançamento EXTRA de nota composta não pode ir pra outra nota pelo caminho
    # antigo; e uma nota que já tem extras sempre usa a regra da soma.
    if lanc and nota:
        extra = conn.execute("SELECT nota_id FROM nota_composicao WHERE lancamento_id = ?", (lanc["id"],)).fetchone()
        if extra and extra[0] != nota["id"]:
            conn.close()
            return {"status": "erro", "erro": "Esse lançamento já está ligado a outra nota fiscal."}
        if conn.execute("SELECT 1 FROM nota_composicao WHERE nota_id = ?", (nota["id"],)).fetchone():
            payload.adicionarANota = True
    if payload.adicionarANota and lanc and nota:
        resultado_composto = _adicionar_lancamento_a_nota(conn, lanc, nota, hist, payload)
        if resultado_composto is not None:
            return resultado_composto
        # nota ainda sem nenhum lançamento: segue a regra antiga (1º vínculo normal)

    vinculos_por_campo = {}
    for campo, valor_id in (("lancamento_id", payload.lancamentoId), ("nota_id", payload.notaId), ("historico_id", payload.historicoId)):
        if not valor_id:
            continue
        v = conn.execute(f"SELECT * FROM vinculos WHERE {campo} = ?", (valor_id,)).fetchone()
        if v:
            vinculos_por_campo[campo] = v

    ids_de_vinculos_encontrados = {v["id"] for v in vinculos_por_campo.values()}
    if len(ids_de_vinculos_encontrados) > 1:
        conn.close()
        return {"status": "erro", "erro": "Os registros informados já pertencem a vínculos diferentes. Desvincule antes de criar um novo vínculo."}

    vinculo_alvo = next(iter(vinculos_por_campo.values()), None)
    if vinculo_alvo:
        # Não deixa trocar silenciosamente um lado já preenchido desse vínculo por um
        # id diferente (ex: nota já vinculada tentando ser trocada por outra nota).
        for campo, valor_novo in (("lancamento_id", payload.lancamentoId), ("nota_id", payload.notaId), ("historico_id", payload.historicoId)):
            valor_existente = vinculo_alvo[campo]
            if valor_novo and valor_existente and valor_existente != valor_novo:
                conn.close()
                return {"status": "erro", "erro": "Um dos lados já está vinculado a outro registro. Desvincule antes de criar um novo vínculo."}

    lancamento_id_final = payload.lancamentoId or (vinculo_alvo["lancamento_id"] if vinculo_alvo else None)
    nota_id_final = payload.notaId or (vinculo_alvo["nota_id"] if vinculo_alvo else None)
    historico_id_final = payload.historicoId or (vinculo_alvo["historico_id"] if vinculo_alvo else None)
    lanc_final = lanc or (conn.execute("SELECT * FROM financeiro WHERE id=?", (lancamento_id_final,)).fetchone() if lancamento_id_final else None)
    nota_final = nota or (conn.execute("SELECT * FROM notas_fiscais WHERE id=?", (nota_id_final,)).fetchone() if nota_id_final else None)

    classe_escolhida = None
    if lanc_final and nota_final:
        classe_f = _classificar_financeiro(lanc_final["status"])
        classe_n = _classificar_nota(nota_final["cancelada"], nota_final["data_recebimento"])
        if classe_f != "aberto" and classe_n != "aberto" and classe_f != classe_n:
            if not payload.resolverConflito:
                conn.close()
                raise HTTPException(status_code=409, detail={
                    "status": "conflito",
                    "erro": "Financeiro e nota fiscal têm status incompatíveis.",
                    "conflito": {
                        "lancamentoId": lanc_final["id"],
                        "notaId": nota_final["id"],
                        "financeiro": {"status": lanc_final["status"], "dataRecebimento": lanc_final["data_recebimento"] or ""},
                        "nota": {"cancelada": bool(nota_final["cancelada"]), "dataRecebimento": nota_final["data_recebimento"] or ""},
                    },
                })
            classe_escolhida = classe_f if payload.resolverConflito == "financeiro" else classe_n
        elif classe_f != "aberto":
            classe_escolhida = classe_f
        elif classe_n != "aberto":
            classe_escolhida = classe_n

    agora = _agora_utc().isoformat()
    if vinculo_alvo:
        conn.execute(
            "UPDATE vinculos SET lancamento_id=?, nota_id=?, historico_id=?, atualizado_em=? WHERE id=?",
            (lancamento_id_final, nota_id_final, historico_id_final, agora, vinculo_alvo["id"]),
        )
        vinculo_id = vinculo_alvo["id"]
    else:
        vinculo_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO vinculos (id, lancamento_id, nota_id, historico_id, criado_em, atualizado_em, origem) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (vinculo_id, lancamento_id_final, nota_id_final, historico_id_final, agora, agora, payload.origem),
        )

    if lancamento_id_final and nota_id_final:
        if classe_escolhida:
            if payload.resolverConflito == "nota":
                data_ref = nota_final["data_recebimento"] or lanc_final["data_recebimento"]
            else:
                data_ref = lanc_final["data_recebimento"] or nota_final["data_recebimento"]
            _aplicar_classe_no_financeiro(conn, lancamento_id_final, classe_escolhida, data_ref)
            _aplicar_classe_na_nota(conn, nota_id_final, classe_escolhida, data_ref)
        conn.execute(
            "UPDATE financeiro SET nota_enviada = 1, nota = ?, data_envio_nota = ? WHERE id = ?",
            (nota_final["numero_nota"], nota_final["data_emissao"] or _hoje_br(), lancamento_id_final),
        )
        conn.execute("UPDATE notas_fiscais SET financeiro_id = ? WHERE id = ?", (lancamento_id_final, nota_id_final))

    conn.commit()
    row = conn.execute("SELECT * FROM vinculos WHERE id = ?", (vinculo_id,)).fetchone()
    conn.close()
    return {"status": "ok", "vinculo": row_vinculo(row)}

@app.post("/vinculos")
def criar_vinculo(payload: VinculoCreatePayload, sessao: dict = Depends(exigir_admin)):
    return _criar_vinculo_core(payload)

@app.delete("/vinculos/{vinculo_id}")
def excluir_vinculo(vinculo_id: str, sessao: dict = Depends(exigir_admin)):
    """Desvincula (nunca apaga financeiro/nota/histórico, só o elo entre eles)."""
    conn = conectar_db()
    row = conn.execute("SELECT * FROM vinculos WHERE id = ?", (vinculo_id,)).fetchone()
    if not row:
        conn.close()
        return {"status": "erro", "erro": "Vínculo não encontrado"}
    _desvincular(conn, row)
    conn.commit()
    conn.close()
    return {"status": "ok", "id": vinculo_id}

_COLUNA_DO_LADO = {"relatorio": "historico_id", "nota": "nota_id"}

@app.delete("/vinculos/{vinculo_id}/lado/{lado}")
def desvincular_lado(vinculo_id: str, lado: str, sessao: dict = Depends(exigir_admin)):
    """Tira SÓ um lado do vínculo (o relatório ou a nota), sem apagar nada e sem desfazer
    os outros lados - pra corrigir um vínculo feito errado. Se sobrar só um lado, o
    vínculo deixa de ligar coisas e é removido inteiro (mesma regra da criação)."""
    coluna = _COLUNA_DO_LADO.get(lado)
    if not coluna:
        raise HTTPException(status_code=400, detail="Lado inválido (use 'relatorio' ou 'nota').")
    conn = conectar_db()
    row = conn.execute("SELECT * FROM vinculos WHERE id = ?", (vinculo_id,)).fetchone()
    if not row:
        conn.close()
        return {"status": "erro", "erro": "Vínculo não encontrado"}
    if not row[coluna]:
        conn.close()
        return {"status": "erro", "erro": "Esse vínculo não tem " + ("relatório" if lado == "relatorio" else "nota") + " ligado."}
    if lado == "nota" and conn.execute("SELECT 1 FROM nota_composicao WHERE nota_id = ?", (row["nota_id"],)).fetchone():
        conn.close()
        return {"status": "erro", "erro": "Essa nota tem vários lançamentos (nota composta). Tire os lançamentos extras da nota antes de desvincular."}

    restantes = [c for c in ("lancamento_id", "nota_id", "historico_id") if c != coluna and row[c]]
    if len(restantes) < 2:
        _desvincular(conn, row)  # sobra um lado só: some o vínculo (limpa os espelhos da nota, se houver)
    else:
        conn.execute(f"UPDATE vinculos SET {coluna} = NULL, atualizado_em = ? WHERE id = ?", (_agora_utc().isoformat(), vinculo_id))
        if lado == "nota":
            conn.execute("UPDATE notas_fiscais SET financeiro_id = '' WHERE id = ?", (row["nota_id"],))
            conn.execute(
                "UPDATE financeiro SET nota_enviada = 0, nota = '', data_envio_nota = '' WHERE id = ?",
                (row["lancamento_id"],),
            )
    conn.commit()
    conn.close()
    return {"status": "ok", "id": vinculo_id, "lado": lado}

@app.post("/financeiro")
def salvar_financeiro(payload: FinanceiroPayload, sessao: dict = Depends(exigir_admin)):
    item_id = payload.id or gerar_id()
    data_emissao = payload.dataEmissao or _hoje_br()

    mes_ref, ano_ref = payload.mesReferencia, payload.anoReferencia
    if not mes_ref or not ano_ref:
        mes_ref, ano_ref = parse_mes_ano_referencia(payload.referencia, data_emissao)

    conn = conectar_db()
    conn.execute(
        """INSERT OR REPLACE INTO financeiro
           (id, cliente, referencia, descricao, valor, status, data_emissao, data_recebimento,
            vencimento, data_promessa_pagamento, nota_enviada, data_envio_nota, observacao, nota,
            mes_referencia, ano_referencia)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            item_id, payload.cliente, payload.referencia, payload.descricao, payload.valor,
            payload.status, data_emissao, payload.dataRecebimento,
            payload.vencimento, payload.dataPromessaPagamento, 1 if payload.notaEnviada else 0,
            payload.dataEnvioNota, payload.observacao, payload.nota,
            mes_ref, ano_ref,
        ),
    )
    # Propagação bidirecional de status: se este lançamento estiver vinculado a uma nota
    # fiscal, reflete a mudança de status nela também (mesma transação).
    vinculo = conn.execute("SELECT * FROM vinculos WHERE lancamento_id = ?", (item_id,)).fetchone()
    if vinculo:
        _propagar_status_vinculo(conn, vinculo, origem="financeiro")
    # V17: lançamento EXTRA de nota composta (fica em nota_composicao, não em vinculos)
    extra = conn.execute("SELECT nota_id FROM nota_composicao WHERE lancamento_id = ?", (item_id,)).fetchone()
    if extra:
        _sincronizar_nota_pelos_lancamentos(conn, extra[0])

    # Tarefa "Pendentes de vínculo": se um historicoId foi informado e ele ainda não
    # estiver vinculado a nada, cria/completa o vínculo lançamento+histórico agora.
    # Se este lançamento já tiver um vínculo (ex.: já vinculado a uma nota fiscal),
    # ACRESCENTA o histórico na MESMA linha em vez de pular em silêncio - antes desta
    # correção, esse caso era ignorado sem erro nenhum e o relatório nunca aparecia
    # vinculado na tela de Nota Fiscal (bug V14.1).
    if payload.historicoId:
        ja_vinculado_hist = conn.execute("SELECT 1 FROM vinculos WHERE historico_id = ?", (payload.historicoId,)).fetchone()
        if not ja_vinculado_hist:
            agora = _agora_utc().isoformat()
            if vinculo:
                if not vinculo["historico_id"]:
                    conn.execute(
                        "UPDATE vinculos SET historico_id = ?, atualizado_em = ? WHERE id = ?",
                        (payload.historicoId, agora, vinculo["id"]),
                    )
            else:
                conn.execute(
                    "INSERT INTO vinculos (id, lancamento_id, nota_id, historico_id, criado_em, atualizado_em, origem) "
                    "VALUES (?, ?, NULL, ?, ?, ?, 'importado-historico')",
                    (str(uuid.uuid4()), item_id, payload.historicoId, agora, agora),
                )

    conn.commit()

    row = conn.execute("SELECT * FROM financeiro WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    return {"status": "ok", "lancamento": row_financeiro(row)}

@app.delete("/financeiro/{item_id}")
def excluir_financeiro(item_id: str, sessao: dict = Depends(exigir_admin)):
    conn = conectar_db()
    _cascade_excluir_vinculos_de(conn, lancamento_id=item_id)
    conn.execute("DELETE FROM nota_composicao WHERE lancamento_id = ?", (item_id,))  # V17: só o elo
    conn.execute("DELETE FROM financeiro WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    return {"status": "ok", "id": item_id}

@app.get("/historico-pdfs")
def listar_historico_pdfs(sessao: dict = Depends(obter_sessao)):
    conn = conectar_db()
    rows = conn.execute("SELECT * FROM historico_pdfs ORDER BY criado_em DESC").fetchall()
    conn.close()
    return {"status": "ok", "historico": [row_historico_resumo(r) for r in rows]}

@app.get("/historico-pdfs/{item_id}")
def obter_historico_pdf(item_id: str, sessao: dict = Depends(obter_sessao)):
    conn = conectar_db()
    row = conn.execute("SELECT * FROM historico_pdfs WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    if not row:
        return {"status": "erro", "erro": "Registro não encontrado"}
    item = row_historico_resumo(row)
    item["dados"] = json.loads(row["dados_json"]) if row["dados_json"] else None
    return {"status": "ok", "item": item}

@app.post("/historico-pdfs/upload")
async def upload_historico_pdfs(files: List[UploadFile] = File(...), sessao: dict = Depends(exigir_admin)):
    criados = []
    erros = []
    conn = conectar_db()
    for arquivo in files:
        conteudo = await arquivo.read()
        erro = _validar_pdf_upload(conteudo, arquivo.filename or "")
        if erro:
            erros.append({"arquivo": arquivo.filename, "erro": erro})
            continue

        nome_fisico = f"{uuid.uuid4()}.pdf"
        caminho = UPLOAD_RELATORIOS_DIR / nome_fisico
        caminho.write_bytes(conteudo)

        texto = extrair_texto_pdf(caminho)
        extraido = parse_relatorio_ytalseg(texto, caminho)

        item_id = gerar_id()
        criado_em = _agora_utc().isoformat()
        cliente = extraido["cliente"] if extraido else ""
        referencia = extraido["referencia"] if extraido else ""
        valor = extraido["valor"] if extraido else 0.0
        tipo = extraido["tipo"] if extraido else "Cliente"
        mes_ref, ano_ref = parse_mes_ano_sem_fallback(referencia)

        conn.execute(
            """INSERT INTO historico_pdfs
               (id, tipo, cliente, referencia, valor, criado_em, arquivo_nome, tem_arquivo, dados_json,
                origem, data_documento, arquivo_nome_original, mes_referencia, ano_referencia)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (item_id, tipo, cliente, referencia, valor, criado_em, nome_fisico, 1, None,
             "importado", "", arquivo.filename or nome_fisico, mes_ref, ano_ref),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM historico_pdfs WHERE id = ?", (item_id,)).fetchone()
        criados.append(row_historico_resumo(row))
    conn.close()
    return {"status": "ok", "itens": criados, "erros": erros}

@app.post("/historico-pdfs/{item_id}/arquivo")
async def anexar_arquivo_historico_pdf(item_id: str, arquivo: UploadFile = File(...), sessao: dict = Depends(exigir_admin)):
    """Anexa um PDF a um registro do histórico que JÁ EXISTE - usado tanto pelo botão
    'Anexar PDF' (relatórios antigos só-com-dados) quanto pelo passo opcional depois de
    'Salvar PDF Cliente/Interno' (V15). Nunca cria um registro novo. Se o registro já
    tiver um arquivo, recusa (409) em vez de substituir sem avisar - evita apagar um
    arquivo por engano; quem quiser trocar precisa excluir o registro e subir de novo."""
    conn = conectar_db()
    row = conn.execute("SELECT * FROM historico_pdfs WHERE id = ?", (item_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Registro do histórico não encontrado")
    if row["tem_arquivo"]:
        conn.close()
        raise HTTPException(status_code=409, detail="Este registro já tem um arquivo anexado.")

    conteudo = await arquivo.read()
    erro = _validar_pdf_upload(conteudo, arquivo.filename or "")
    if erro:
        conn.close()
        raise HTTPException(status_code=400, detail=erro)

    nome_fisico = f"{uuid.uuid4()}.pdf"
    caminho = UPLOAD_RELATORIOS_DIR / nome_fisico
    caminho.write_bytes(conteudo)

    conn.execute(
        "UPDATE historico_pdfs SET arquivo_nome = ?, tem_arquivo = 1, arquivo_nome_original = ? WHERE id = ?",
        (nome_fisico, arquivo.filename or nome_fisico, item_id),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM historico_pdfs WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    return {"status": "ok", "item": row_historico_resumo(row)}

@app.patch("/historico-pdfs/{item_id}")
def editar_historico_pdf(item_id: str, payload: HistoricoPdfEditPayload, sessao: dict = Depends(exigir_admin)):
    conn = conectar_db()
    row = conn.execute("SELECT * FROM historico_pdfs WHERE id = ?", (item_id,)).fetchone()
    if not row:
        conn.close()
        return {"status": "erro", "erro": "Registro não encontrado"}

    mapa = {
        "cliente": "cliente", "tipo": "tipo", "referencia": "referencia",
        "valor": "valor", "dataDocumento": "data_documento",
    }
    campos = []
    valores = []
    dados = payload.dict()
    for chave_payload, coluna in mapa.items():
        if dados.get(chave_payload) is not None:
            campos.append(f"{coluna} = ?")
            valores.append(dados[chave_payload])

    # Se a Referência foi editada no formulário de confirmação, recalcula mês/ano
    # em silêncio (sem campo novo na UI) a partir do texto que o usuário confirmou.
    if dados.get("referencia") is not None:
        mes_ref, ano_ref = parse_mes_ano_sem_fallback(dados["referencia"])
        campos.append("mes_referencia = ?")
        valores.append(mes_ref)
        campos.append("ano_referencia = ?")
        valores.append(ano_ref)

    if campos:
        valores.append(item_id)
        conn.execute(f"UPDATE historico_pdfs SET {', '.join(campos)} WHERE id = ?", valores)
        conn.commit()

    row = conn.execute("SELECT * FROM historico_pdfs WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    return {"status": "ok", "item": row_historico_resumo(row)}

@app.get("/historico-pdfs/{item_id}/arquivo")
def obter_arquivo_historico_pdf(item_id: str, baixar: int = 0, sessao: dict = Depends(obter_sessao)):
    conn = conectar_db()
    row = conn.execute("SELECT * FROM historico_pdfs WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    if not row or not row["tem_arquivo"] or not row["arquivo_nome"]:
        raise HTTPException(status_code=404, detail="Arquivo não encontrado")

    caminho = UPLOAD_RELATORIOS_DIR / row["arquivo_nome"]
    if not caminho.exists():
        raise HTTPException(status_code=404, detail="Arquivo não encontrado no disco")

    nome_exibicao = row["arquivo_nome_original"] or row["arquivo_nome"]
    if baixar:
        return FileResponse(caminho, media_type="application/pdf", filename=nome_exibicao)
    return FileResponse(
        caminho,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{nome_exibicao}"'},
    )

@app.post("/historico-pdfs")
def salvar_historico_pdf(payload: HistoricoPdfPayload, sessao: dict = Depends(exigir_admin)):
    item_id = payload.id or gerar_id()
    criado_em = _agora_utc().isoformat()
    dados_json = json.dumps(payload.dados, ensure_ascii=False) if payload.dados else None
    mes_ref, ano_ref = parse_mes_ano_sem_fallback(payload.referencia)
    conn = conectar_db()
    conn.execute(
        """INSERT OR REPLACE INTO historico_pdfs
           (id, tipo, cliente, referencia, valor, criado_em, arquivo_nome, tem_arquivo, dados_json,
            mes_referencia, ano_referencia)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (item_id, payload.tipo, payload.cliente, payload.referencia, payload.valor, criado_em, None, 0, dados_json,
         mes_ref, ano_ref),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM historico_pdfs WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    return {"status": "ok", "item": row_historico_resumo(row)}

@app.delete("/historico-pdfs/{item_id}")
def excluir_historico_pdf(item_id: str, sessao: dict = Depends(exigir_admin)):
    conn = conectar_db()
    row = conn.execute("SELECT * FROM historico_pdfs WHERE id = ?", (item_id,)).fetchone()
    if row and row["tem_arquivo"] and row["arquivo_nome"]:
        caminho = UPLOAD_RELATORIOS_DIR / row["arquivo_nome"]
        if caminho.exists():
            caminho.unlink()
    _cascade_excluir_vinculos_de(conn, historico_id=item_id)
    conn.execute("DELETE FROM historico_pdfs WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    return {"status": "ok", "id": item_id}

@app.delete("/historico-pdfs")
def limpar_historico_pdfs(sessao: dict = Depends(exigir_admin)):
    conn = conectar_db()
    conn.execute("DELETE FROM historico_pdfs")
    conn.commit()
    conn.close()
    return {"status": "ok"}

_NOME_PADRAO = {PADRAO_SP: "Prefeitura de São Paulo (padrão antigo)", PADRAO_NACIONAL: "Emissor Nacional — DANFSe v2.0"}

def _numero_sem_zeros(numero) -> str:
    return (str(numero or "").strip().lstrip("0")) or ""

def _procurar_nota_duplicada(conn, dados: dict, sha256: str = ""):
    """Como uma nota é identificada como única (V16): mesmo arquivo PDF, ou mesma chave de
    acesso/identificador nacional, ou (mesmo número + mesmo PADRÃO + mesmo tomador). O
    padrão entra na conta porque a numeração do Emissor Nacional recomeçou do 1 — a nota
    nacional nº 1 NÃO é a mesma coisa que uma antiga nº 00000001 da Prefeitura."""
    linhas = conn.execute("SELECT * FROM notas_fiscais").fetchall()
    chave = (dados.get("chaveAcesso") or "").strip()
    for r in linhas:
        ks = r.keys()
        if sha256 and "arquivo_sha256" in ks and r["arquivo_sha256"] == sha256:
            return r, "é o mesmo arquivo PDF"
        if chave and "chave_acesso" in ks and (r["chave_acesso"] or "") == chave:
            return r, "tem a mesma chave de acesso"
    numero = _numero_sem_zeros(dados.get("numeroNota"))
    if not numero:
        return None, ""
    padrao = dados.get("padrao") or PADRAO_SP
    for r in linhas:
        r_padrao = (r["padrao_nota"] if "padrao_nota" in r.keys() else "") or PADRAO_SP
        if r_padrao != padrao or _numero_sem_zeros(r["numero_nota"]) != numero:
            continue
        if _cliente_bate(dados.get("cliente"), r["cliente"], dados.get("cnpjTomador"), r["cnpj_tomador"]):
            return r, "tem o mesmo número, padrão e cliente"
    return None, ""

def _msg_duplicada(r, motivo: str) -> str:
    return (f"Esta nota já está cadastrada (nº {r['numero_nota'] or '-'} — {r['cliente'] or '-'}): {motivo}. "
            "Nada foi gravado.")

def _gravar_nota(conn, dados: dict, nome_fisico: str, nome_original: str, sha256: str) -> dict:
    item_id = gerar_id()
    cancelada = 1 if "CANCEL" in _sem_acento(dados.get("situacao") or "").upper() else 0
    conn.execute(
        """INSERT INTO notas_fiscais
           (id, numero_nota, cliente, cnpj_tomador, mes_referencia, ano_referencia,
            data_emissao, vencimento, valor, codigo_verificacao, arquivo_nome,
            arquivo_nome_original, criado_em, financeiro_id, cancelada,
            padrao_nota, chave_acesso, codigo_tributacao, competencia, arquivo_sha256)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (item_id, str(dados.get("numeroNota") or "").strip(), (dados.get("cliente") or "").strip(),
         (dados.get("cnpjTomador") or "").strip(), dados.get("mesReferencia"), dados.get("anoReferencia"),
         dados.get("dataEmissao") or "", dados.get("vencimento") or "", float(dados.get("valor") or 0),
         dados.get("codigoVerificacao") or "", nome_fisico, nome_original, _agora_utc().isoformat(), "",
         cancelada, dados.get("padrao") or "", dados.get("chaveAcesso") or "",
         dados.get("codigoTributacao") or "", dados.get("competencia") or "", sha256),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM notas_fiscais WHERE id = ?", (item_id,)).fetchone()
    item = row_nota_fiscal(row)
    item["sugestaoFinanceiroId"] = sugerir_financeiro(
        item["cliente"], item["valor"], item["mesReferencia"], item["anoReferencia"]
    )
    item["padraoDetectado"] = dados.get("padrao") or ""
    item["padraoNome"] = _NOME_PADRAO.get(dados.get("padrao") or "", "Preenchida à mão (padrão não reconhecido)")
    item["avisos"] = dados.get("avisos") or []
    return item

@app.post("/notas-fiscais/upload")
async def upload_notas_fiscais(files: List[UploadFile] = File(...), sessao: dict = Depends(exigir_admin)):
    """V16: detecta sozinho o padrão (Prefeitura SP antigo / DANFSe nacional), aplica o
    extrator certo e SÓ grava quando os campos essenciais vieram. Se faltar algo, o PDF
    fica aguardando em _pendentes e a tela pede preenchimento manual (lista 'manuais') —
    nunca mais nasce registro vazio com cliente '-' e R$ 0,00."""
    criados, erros, manuais = [], [], []
    conn = conectar_db()
    for arquivo in files:
        nome_original = arquivo.filename or "nota.pdf"
        conteudo = await arquivo.read()
        erro = _validar_pdf_upload(conteudo, nome_original)
        if erro:
            erros.append({"arquivo": nome_original, "erro": erro})
            continue

        sha256 = hashlib.sha256(conteudo).hexdigest()
        nome_fisico = f"{uuid.uuid4()}.pdf"
        caminho_pendente = UPLOAD_NOTAS_PENDENTES_DIR / nome_fisico
        caminho_pendente.write_bytes(conteudo)

        dados = extrair_nfse(caminho_pendente)

        duplicada, motivo = _procurar_nota_duplicada(conn, dados, sha256)
        if duplicada:
            caminho_pendente.unlink(missing_ok=True)
            erros.append({"arquivo": nome_original, "erro": _msg_duplicada(duplicada, motivo), "duplicada": True})
            continue

        faltando = campos_essenciais_faltando(dados)
        if faltando:
            # guarda o que foi detectado no servidor (padrão, chave, hash) pra não depender do navegador
            (UPLOAD_NOTAS_PENDENTES_DIR / f"{nome_fisico}.json").write_text(
                json.dumps({"dados": dados, "sha256": sha256, "nomeOriginal": nome_original}, ensure_ascii=False),
                encoding="utf-8",
            )
            if dados.get("padrao"):
                mensagem = (f"Reconheci o padrão ({_NOME_PADRAO[dados['padrao']]}), mas não consegui ler: "
                            f"{', '.join(faltando)}. Confira e preencha à mão — a nota só é gravada depois disso.")
            else:
                mensagem = ("Não reconheci o padrão desta nota (não parece NFS-e da Prefeitura de SP nem do "
                            "Emissor Nacional). Preencha os dados à mão — a nota só é gravada depois disso.")
            manuais.append({
                "token": nome_fisico, "arquivoNomeOriginal": nome_original,
                "padraoDetectado": dados.get("padrao") or "",
                "padraoNome": _NOME_PADRAO.get(dados.get("padrao") or "", "Padrão não reconhecido"),
                "faltando": faltando, "mensagem": mensagem, "avisos": dados.get("avisos") or [],
                "dados": {k: dados.get(k) for k in (
                    "numeroNota", "cliente", "cnpjTomador", "mesReferencia", "anoReferencia",
                    "dataEmissao", "vencimento", "valor", "codigoVerificacao")},
            })
            continue

        caminho_final = UPLOAD_NOTAS_DIR / nome_fisico
        shutil.move(str(caminho_pendente), str(caminho_final))
        criados.append(_gravar_nota(conn, dados, nome_fisico, nome_original, sha256))
    conn.close()
    return {"status": "ok", "itens": criados, "erros": erros, "manuais": manuais}

_TOKEN_PENDENTE_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.pdf$")

class NotaManualPayload(BaseModel):
    token: str
    numeroNota: str = ""
    cliente: str = ""
    cnpjTomador: str = ""
    mesReferencia: Optional[int] = None
    anoReferencia: Optional[int] = None
    dataEmissao: str = ""
    vencimento: str = ""
    valor: float = 0
    codigoVerificacao: str = ""

def _caminho_pendente(token: str) -> Path:
    if not _TOKEN_PENDENTE_RE.match(token or ""):
        raise HTTPException(status_code=400, detail="Identificador de arquivo inválido.")
    caminho = UPLOAD_NOTAS_PENDENTES_DIR / token
    if not caminho.exists():
        raise HTTPException(status_code=404, detail="Esse PDF não está mais aguardando — envie a nota de novo.")
    return caminho

@app.post("/notas-fiscais/manual")
def concluir_nota_manual(payload: NotaManualPayload, sessao: dict = Depends(exigir_admin)):
    """Grava uma nota cujo PDF já subiu mas a extração ficou incompleta, com os dados
    digitados pelo admin. Os mesmos campos essenciais são exigidos."""
    caminho = _caminho_pendente(payload.token)
    meta_path = UPLOAD_NOTAS_PENDENTES_DIR / f"{payload.token}.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        meta = {}
    detectado = meta.get("dados") or {}
    dados = {
        **{k: detectado.get(k) for k in ("padrao", "chaveAcesso", "codigoTributacao", "competencia", "situacao")},
        "numeroNota": payload.numeroNota.strip(), "cliente": payload.cliente.strip(),
        "cnpjTomador": payload.cnpjTomador.strip(), "mesReferencia": payload.mesReferencia,
        "anoReferencia": payload.anoReferencia, "dataEmissao": payload.dataEmissao,
        "vencimento": payload.vencimento, "valor": payload.valor,
        "codigoVerificacao": payload.codigoVerificacao.strip(),
    }
    # padrão não reconhecido + preenchida à mão fica marcada como 'manual' (não como SP)
    dados["padrao"] = dados.get("padrao") or PADRAO_MANUAL
    faltando = campos_essenciais_faltando(dados)
    if faltando:
        raise HTTPException(status_code=400, detail=f"Preencha antes de salvar: {', '.join(faltando)}.")
    sha256 = meta.get("sha256") or hashlib.sha256(caminho.read_bytes()).hexdigest()
    conn = conectar_db()
    duplicada, motivo = _procurar_nota_duplicada(conn, dados, sha256)
    if duplicada:
        conn.close()
        raise HTTPException(status_code=409, detail=_msg_duplicada(duplicada, motivo))
    shutil.move(str(caminho), str(UPLOAD_NOTAS_DIR / payload.token))
    meta_path.unlink(missing_ok=True)
    item = _gravar_nota(conn, dados, payload.token, meta.get("nomeOriginal") or payload.token, sha256)
    conn.close()
    return {"status": "ok", "item": item}

@app.delete("/notas-fiscais/manual/{token}")
def descartar_nota_manual(token: str, sessao: dict = Depends(exigir_admin)):
    """Descarta um PDF que estava aguardando preenchimento manual (nunca virou registro)."""
    caminho = _caminho_pendente(token)
    caminho.unlink(missing_ok=True)
    (UPLOAD_NOTAS_PENDENTES_DIR / f"{token}.json").unlink(missing_ok=True)
    return {"status": "ok"}

@app.get("/notas-fiscais")
def listar_notas_fiscais(mes: Optional[int] = None, ano: Optional[int] = None, cliente: Optional[str] = None, sessao: dict = Depends(obter_sessao)):
    conn = conectar_db()
    rows = conn.execute("SELECT * FROM notas_fiscais ORDER BY criado_em DESC").fetchall()
    # V17: quantos lançamentos e quanto somam por nota (nota composta)
    resumo_comp = {}
    for r in conn.execute(
        "SELECT x.nota_id AS nota_id, COUNT(*) AS qtd, SUM(COALESCE(f.valor, 0)) AS soma FROM ("
        "  SELECT nota_id, lancamento_id FROM vinculos WHERE nota_id IS NOT NULL AND lancamento_id IS NOT NULL"
        "  UNION SELECT nota_id, lancamento_id FROM nota_composicao"
        ") x JOIN financeiro f ON f.id = x.lancamento_id GROUP BY x.nota_id"
    ).fetchall():
        resumo_comp[r["nota_id"]] = {"qtdLancamentos": r["qtd"], "somaLancamentos": round(r["soma"] or 0, 2)}
    conn.close()
    itens = []
    for r in rows:
        item = row_nota_fiscal(r)
        item.update(resumo_comp.get(r["id"], {"qtdLancamentos": 0, "somaLancamentos": 0}))
        itens.append(item)
    if mes:
        itens = [i for i in itens if i["mesReferencia"] == mes]
    if ano:
        itens = [i for i in itens if i["anoReferencia"] == ano]
    if cliente:
        c = cliente.strip().lower()
        itens = [i for i in itens if c in i["cliente"].lower()]
    return {"status": "ok", "notas": itens}

@app.post("/notas-fiscais/marcar-recebidas")
def marcar_notas_recebidas(payload: MarcarRecebidasPayload, sessao: dict = Depends(exigir_admin)):
    """Marca em lote uma lista de notas como recebidas, todas com a mesma data.
    Notas canceladas são puladas (não faz sentido marcar cancelada como recebida)."""
    if not payload.ids:
        return {"status": "erro", "erro": "Nenhuma nota selecionada"}
    conn = conectar_db()
    atualizadas = []
    puladas = []
    for item_id in payload.ids:
        row = conn.execute("SELECT * FROM notas_fiscais WHERE id = ?", (item_id,)).fetchone()
        if not row:
            continue
        if row["cancelada"]:
            puladas.append(item_id)
            continue
        conn.execute(
            "UPDATE notas_fiscais SET data_recebimento = ? WHERE id = ?",
            (payload.dataRecebimento, item_id),
        )
        _propagar_da_nota(conn, item_id)  # V17: inclui todos os lançamentos de nota composta
        atualizadas.append(item_id)
    conn.commit()
    conn.close()
    return {"status": "ok", "atualizadas": atualizadas, "puladas": puladas}

@app.patch("/notas-fiscais/{item_id}")
def editar_nota_fiscal(item_id: str, payload: NotaFiscalEditPayload, sessao: dict = Depends(exigir_admin)):
    conn = conectar_db()
    row = conn.execute("SELECT * FROM notas_fiscais WHERE id = ?", (item_id,)).fetchone()
    if not row:
        conn.close()
        return {"status": "erro", "erro": "Registro não encontrado"}

    mapa = {
        "numeroNota": "numero_nota", "cliente": "cliente", "cnpjTomador": "cnpj_tomador",
        "mesReferencia": "mes_referencia", "anoReferencia": "ano_referencia",
        "dataEmissao": "data_emissao", "vencimento": "vencimento", "valor": "valor",
        "codigoVerificacao": "codigo_verificacao", "cancelada": "cancelada",
        "dataRecebimento": "data_recebimento",
    }
    campos = []
    valores = []
    dados = payload.dict()
    for chave_payload, coluna in mapa.items():
        if dados.get(chave_payload) is not None:
            valor_gravado = dados[chave_payload]
            if isinstance(valor_gravado, str):
                # V16.2: espaço sobrando no começo/fim fazia o mesmo cliente parecer outro
                valor_gravado = re.sub(r"\s+", " ", valor_gravado).strip()
            if isinstance(valor_gravado, bool):
                valor_gravado = 1 if valor_gravado else 0
            campos.append(f"{coluna} = ?")
            valores.append(valor_gravado)

    if campos:
        valores.append(item_id)
        conn.execute(f"UPDATE notas_fiscais SET {', '.join(campos)} WHERE id = ?", valores)
        # dataRecebimento ou cancelada explícitos -> reflete no lançamento vinculado, se
        # houver (propagação bidirecional de status via a tabela vinculos).
        if dados.get("dataRecebimento") is not None or dados.get("cancelada") is not None:
            _propagar_da_nota(conn, item_id)  # V17: inclui todos os lançamentos de nota composta
        conn.commit()

    row = conn.execute("SELECT * FROM notas_fiscais WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    return {"status": "ok", "item": row_nota_fiscal(row)}

@app.patch("/notas-fiscais/{item_id}/cobranca")
def registrar_cobranca_nota(item_id: str, payload: CobrancaPayload, sessao: dict = Depends(exigir_admin)):
    # Só existe pra notas SEM vínculo com o Financeiro (aba Cobrança, V10) - quando há
    # vínculo, o registro de cobrança é feito via POST /financeiro (mesmo fluxo de sempre),
    # que já propaga pro lado da nota. Este endpoint nunca toca em cancelada/data_recebimento
    # nem dispara propagação de vínculo - é só a etiqueta de "última cobrança" da própria nota.
    conn = conectar_db()
    row = conn.execute("SELECT * FROM notas_fiscais WHERE id = ?", (item_id,)).fetchone()
    if not row:
        conn.close()
        return {"status": "erro", "erro": "Registro não encontrado"}

    if payload.status == "":
        conn.execute(
            "UPDATE notas_fiscais SET cobranca_status = '', cobranca_data = '', cobranca_obs = '' WHERE id = ?",
            (item_id,),
        )
    else:
        campos = []
        valores = []
        if payload.status is not None:
            campos.append("cobranca_status = ?")
            valores.append(payload.status)
            campos.append("cobranca_data = ?")
            valores.append(payload.data or _hoje_br())
        elif payload.data is not None:
            campos.append("cobranca_data = ?")
            valores.append(payload.data)
        if payload.obs is not None:
            campos.append("cobranca_obs = ?")
            valores.append(payload.obs)
        if campos:
            valores.append(item_id)
            conn.execute(f"UPDATE notas_fiscais SET {', '.join(campos)} WHERE id = ?", valores)

    conn.commit()
    row = conn.execute("SELECT * FROM notas_fiscais WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    return {"status": "ok", "item": row_nota_fiscal(row)}

@app.get("/notas-fiscais/{item_id}/arquivo")
def obter_arquivo_nota_fiscal(item_id: str, baixar: int = 0, sessao: dict = Depends(obter_sessao)):
    conn = conectar_db()
    row = conn.execute("SELECT * FROM notas_fiscais WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    if not row or not row["arquivo_nome"]:
        raise HTTPException(status_code=404, detail="Arquivo não encontrado")

    caminho = UPLOAD_NOTAS_DIR / row["arquivo_nome"]
    if not caminho.exists():
        raise HTTPException(status_code=404, detail="Arquivo não encontrado no disco")

    nome_exibicao = row["arquivo_nome_original"] or row["arquivo_nome"]
    if baixar:
        return FileResponse(caminho, media_type="application/pdf", filename=nome_exibicao)
    return FileResponse(
        caminho,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{nome_exibicao}"'},
    )

@app.delete("/notas-fiscais/{item_id}")
def excluir_nota_fiscal(item_id: str, sessao: dict = Depends(exigir_admin)):
    conn = conectar_db()
    row = conn.execute("SELECT * FROM notas_fiscais WHERE id = ?", (item_id,)).fetchone()
    if row and row["arquivo_nome"]:
        caminho = UPLOAD_NOTAS_DIR / row["arquivo_nome"]
        if caminho.exists():
            caminho.unlink()
    _cascade_excluir_vinculos_de(conn, nota_id=item_id)
    # V17: lançamentos extras da nota composta perdem a nota (os lançamentos ficam)
    for extra in conn.execute("SELECT lancamento_id FROM nota_composicao WHERE nota_id = ?", (item_id,)).fetchall():
        conn.execute("UPDATE financeiro SET nota_enviada = 0, nota = '', data_envio_nota = '' WHERE id = ?", (extra[0],))
    conn.execute("DELETE FROM nota_composicao WHERE nota_id = ?", (item_id,))
    conn.execute("DELETE FROM notas_fiscais WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    return {"status": "ok", "id": item_id}

@app.post("/notas-fiscais/{item_id}/vincular")
def vincular_nota_financeiro(item_id: str, payload: VincularFinanceiroPayload, sessao: dict = Depends(exigir_admin)):
    """Mantido como wrapper fino sobre a lógica de /vinculos (usado pelo banner de
    sugestão automática do upload de notas) - preserva o formato de resposta antigo
    ({lancamento, item}) pra não quebrar o frontend existente. Um 409 de conflito
    propaga normalmente (o chamador HTTP recebe o mesmo status code)."""
    resultado = _criar_vinculo_core(
        VinculoCreatePayload(lancamentoId=payload.financeiroId, notaId=item_id, origem="sugerido-confirmado")
    )
    if resultado.get("status") != "ok":
        return resultado

    conn = conectar_db()
    lanc_atualizado = conn.execute("SELECT * FROM financeiro WHERE id = ?", (payload.financeiroId,)).fetchone()
    nota_atualizada = conn.execute("SELECT * FROM notas_fiscais WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    if not lanc_atualizado or not nota_atualizada:
        return {"status": "erro", "erro": "Nota ou lançamento não encontrado"}
    return {"status": "ok", "lancamento": row_financeiro(lanc_atualizado), "item": row_nota_fiscal(nota_atualizada)}

@app.get("/equipe")
def listar_equipe(sessao: dict = Depends(obter_sessao)):
    conn = conectar_db()
    rows = conn.execute("SELECT * FROM equipe ORDER BY nome ASC").fetchall()
    conn.close()
    return {"status": "ok", "equipe": [row_equipe(r) for r in rows]}

@app.post("/equipe")
def salvar_equipe(payload: EquipePayload, sessao: dict = Depends(exigir_admin)):
    item_id = payload.id or gerar_id()
    conn = conectar_db()
    conn.execute(
        """INSERT OR REPLACE INTO equipe (id, nome, funcao, telefone, admissao, ativo, diaria, comissao, documentos, validade)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (item_id, payload.nome, payload.funcao, payload.telefone, payload.admissao, 1 if payload.ativo else 0, payload.diaria, payload.comissao, payload.documentos, payload.validade),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM equipe WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    return {"status": "ok", "colaborador": row_equipe(row)}

@app.delete("/equipe/{item_id}")
def excluir_equipe(item_id: str, sessao: dict = Depends(exigir_admin)):
    conn = conectar_db()
    conn.execute("DELETE FROM equipe WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    return {"status": "ok", "id": item_id}

@app.post("/backup")
def criar_backup(sessao: dict = Depends(exigir_admin)):
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        if not DB_PATH.exists():
            return {"status": "erro", "erro": "Banco SQLite não encontrado."}
        nome = f"ytalseg_erp_backup_{_agora_br().strftime('%Y%m%d_%H%M%S')}.db"
        destino = BACKUP_DIR / nome
        shutil.copy2(DB_PATH, destino)
        return {"status": "ok", "arquivo": nome, "caminho": str(destino), "pasta": str(BACKUP_DIR)}
    except Exception as e:
        return {"status": "erro", "erro": str(e)}

@app.get("/sistema-info")
def sistema_info(sessao: dict = Depends(exigir_admin)):
    return {
        "status": "ok",
        "data_dir": str(DATA_DIR),
        "db_path": str(DB_PATH),
        "backup_dir": str(BACKUP_DIR),
        "empresas_path": str(EMPRESAS_PATH),
    }

# ===== V18: GUIAS DAS (Simples Nacional) =====
# Aba "DAS" em Gestão: guarda as guias do Simples Nacional que a contabilidade manda por
# e-mail, com competência, vencimento, valor, PDF e status (em aberto / pago), pra somar
# quanto foi pago por mês e por ano. Tabela nova e só aditiva — não mexe em nada existente.
UPLOAD_DAS_DIR = UPLOAD_DIR / "das"
UPLOAD_DAS_DIR.mkdir(parents=True, exist_ok=True)

_MESES_DAS = {
    "janeiro": 1, "fevereiro": 2, "marco": 3, "abril": 4, "maio": 5, "junho": 6,
    "julho": 7, "agosto": 8, "setembro": 9, "outubro": 10, "novembro": 11, "dezembro": 12,
}

def _init_das_db():
    conn = conectar_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS das_guias (
            id TEXT PRIMARY KEY,
            competencia_mes INTEGER,
            competencia_ano INTEGER,
            vencimento TEXT DEFAULT '',
            numero_documento TEXT DEFAULT '',
            valor REAL DEFAULT 0,
            status TEXT DEFAULT 'em_aberto',
            data_pagamento TEXT DEFAULT '',
            valor_pago REAL,
            observacao TEXT DEFAULT '',
            arquivo_nome TEXT DEFAULT '',
            arquivo_nome_original TEXT DEFAULT '',
            arquivo_sha256 TEXT DEFAULT '',
            criado_em TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()

_init_das_db()

def extrair_das(caminho: Path) -> dict:
    """Lê um PDF de DAS do Simples Nacional (texto nativo ou OCR) e devolve competência,
    vencimento, número do documento e valor total. Campos não encontrados ficam vazios."""
    texto = extrair_texto_pdf(caminho) or ""
    plano = _sem_acento(texto)
    dados = {"competenciaMes": None, "competenciaAno": None, "vencimento": "", "numeroDocumento": "",
             "valor": 0.0, "ehDas": False}
    if not re.search(r"Documento\s+de\s+Arrecada", plano, re.I) or not re.search(r"Simples\s+Nacional", plano, re.I):
        return dados
    dados["ehDas"] = True
    pos = re.search(r"Periodo\s+de\s+Apura", plano, re.I)
    trecho = plano[pos.start():pos.start() + 400] if pos else plano
    m = re.search(r"(janeiro|fevereiro|marco|abril|maio|junho|julho|agosto|setembro|outubro|novembro|dezembro)\s*/\s*(\d{4})", trecho, re.I)
    if m:
        dados["competenciaMes"] = _MESES_DAS[m.group(1).lower()]
        dados["competenciaAno"] = int(m.group(2))
    else:
        m = re.search(r"\b(0[1-9]|1[0-2])\s*/\s*(20\d{2})\b", trecho)
        if m:
            dados["competenciaMes"], dados["competenciaAno"] = int(m.group(1)), int(m.group(2))
    datas = re.findall(r"\b(\d{2}/\d{2}/\d{4})\b", trecho)
    if datas:
        dados["vencimento"] = _data_br_para_iso(datas[0])
    m = re.search(r"\b(\d{2}\.\d{2}\.\d{5}\.\d{7}-\d)\b", plano)
    if m:
        dados["numeroDocumento"] = m.group(1)
    # ordem de confiança: valor logo abaixo de "Valor Total do Documento"; o "Valor:" do bloco
    # PIX; o "08 VALOR TOTAL" do layout antigo (até 2018); a linha "Totais" da composição.
    m = re.search(r"Valor\s+Total\s+do\s+Documento\s*[\s:]*([\d.]+,\d{2})", plano, re.I)
    if not m:
        m = re.search(r"\bValor:\s*([\d.]+,\d{2})", plano)
    if not m:
        m = re.search(r"VALOR\s+TOTAL\s+([\d.]+,\d{2})", plano)
    if not m:
        m = re.search(r"\bTotais\s+([\d.]+,\d{2})", plano)
    if m:
        dados["valor"] = _valor_brl_para_float(m.group(1))
    if not dados["vencimento"]:
        m = re.search(r"Pagar\s+(?:este\s+documento\s+)?ate:?\s*(\d{2}/\d{2}/\d{4})", plano, re.I)
        if m:
            dados["vencimento"] = _data_br_para_iso(m.group(1))
    return dados

def _das_faltando(d: dict) -> list:
    faltando = []
    if not d.get("competenciaMes") or not d.get("competenciaAno"):
        faltando.append("competência")
    if not d.get("vencimento"):
        faltando.append("vencimento")
    if not d.get("valor"):
        faltando.append("valor")
    return faltando

def row_das(row) -> dict:
    return {
        "id": row["id"],
        "competenciaMes": row["competencia_mes"],
        "competenciaAno": row["competencia_ano"],
        "vencimento": row["vencimento"] or "",
        "numeroDocumento": row["numero_documento"] or "",
        "valor": float(row["valor"] or 0),
        "status": row["status"] or "em_aberto",
        "dataPagamento": row["data_pagamento"] or "",
        "valorPago": row["valor_pago"],
        "observacao": row["observacao"] or "",
        "temArquivo": bool(row["arquivo_nome"]),
        "arquivoNomeOriginal": row["arquivo_nome_original"] or "",
        "criadoEm": row["criado_em"],
    }

def _das_duplicada(conn, sha256: str, numero: str):
    if sha256:
        r = conn.execute("SELECT * FROM das_guias WHERE arquivo_sha256 = ?", (sha256,)).fetchone()
        if r:
            return r
    if numero:
        r = conn.execute("SELECT * FROM das_guias WHERE numero_documento = ?", (numero,)).fetchone()
        if r:
            return r
    return None

@app.post("/das/upload")
async def upload_das(files: List[UploadFile] = File(...), sessao: dict = Depends(exigir_admin)):
    """Sobe um ou vários PDFs de DAS. Grava só quando competência, vencimento e valor foram
    lidos; senão devolve o arquivo em 'manuais' pra completar à mão (nada é gravado antes)."""
    criados, erros, manuais = [], [], []
    conn = conectar_db()
    for arquivo in files:
        nome_original = arquivo.filename or "das.pdf"
        conteudo = await arquivo.read()
        erro = _validar_pdf_upload(conteudo, nome_original)
        if erro:
            erros.append({"arquivo": nome_original, "erro": erro})
            continue
        sha256 = hashlib.sha256(conteudo).hexdigest()
        nome_fisico = f"{uuid.uuid4()}.pdf"
        caminho = UPLOAD_DAS_DIR / nome_fisico
        caminho.write_bytes(conteudo)
        dados = extrair_das(caminho)
        dup = _das_duplicada(conn, sha256, dados.get("numeroDocumento") or "")
        if dup:
            caminho.unlink(missing_ok=True)
            erros.append({"arquivo": nome_original, "duplicada": True,
                          "erro": f"Este DAS já está cadastrado (competência {dup['competencia_mes']:02d}/{dup['competencia_ano']}). Nada foi gravado."})
            continue
        faltando = _das_faltando(dados)
        if not dados.get("ehDas") or faltando:
            manuais.append({"token": nome_fisico, "arquivoNomeOriginal": nome_original,
                            "faltando": faltando or ["competência", "vencimento", "valor"],
                            "mensagem": ("Não parece um DAS do Simples Nacional." if not dados.get("ehDas")
                                         else f"Não consegui ler: {', '.join(faltando)}. Preencha à mão."),
                            "dados": dados, "sha256": sha256})
            continue
        criados.append(_gravar_das(conn, dados, nome_fisico, nome_original, sha256))
    conn.close()
    return {"status": "ok", "itens": criados, "erros": erros, "manuais": manuais}

def _gravar_das(conn, dados: dict, nome_fisico: str, nome_original: str, sha256: str,
                status: str = "em_aberto", data_pagamento: str = "", observacao: str = "") -> dict:
    item_id = gerar_id()
    conn.execute(
        """INSERT INTO das_guias (id, competencia_mes, competencia_ano, vencimento, numero_documento, valor,
           status, data_pagamento, observacao, arquivo_nome, arquivo_nome_original, arquivo_sha256, criado_em)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (item_id, dados.get("competenciaMes"), dados.get("competenciaAno"), dados.get("vencimento") or "",
         dados.get("numeroDocumento") or "", float(dados.get("valor") or 0), status, data_pagamento,
         observacao, nome_fisico, nome_original, sha256, _agora_utc().isoformat()),
    )
    conn.commit()
    return row_das(conn.execute("SELECT * FROM das_guias WHERE id = ?", (item_id,)).fetchone())

class DasManualPayload(BaseModel):
    token: str
    competenciaMes: int
    competenciaAno: int
    vencimento: str
    valor: float
    numeroDocumento: str = ""

_TOKEN_DAS_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.pdf$")

@app.post("/das/manual")
def concluir_das_manual(payload: DasManualPayload, sessao: dict = Depends(exigir_admin)):
    if not _TOKEN_DAS_RE.match(payload.token or ""):
        raise HTTPException(status_code=400, detail="Identificador de arquivo inválido.")
    caminho = UPLOAD_DAS_DIR / payload.token
    if not caminho.exists():
        raise HTTPException(status_code=404, detail="Esse PDF não está mais aguardando — envie de novo.")
    dados = payload.model_dump()
    if _das_faltando(dados):
        raise HTTPException(status_code=400, detail=f"Preencha antes de salvar: {', '.join(_das_faltando(dados))}.")
    conn = conectar_db()
    ocupado = conn.execute("SELECT 1 FROM das_guias WHERE arquivo_nome = ?", (payload.token,)).fetchone()
    if ocupado:
        conn.close()
        raise HTTPException(status_code=409, detail="Este arquivo já foi gravado.")
    sha256 = hashlib.sha256(caminho.read_bytes()).hexdigest()
    dup = _das_duplicada(conn, sha256, payload.numeroDocumento.strip())
    if dup:
        conn.close()
        raise HTTPException(status_code=409, detail="Este DAS já está cadastrado.")
    item = _gravar_das(conn, dados, payload.token, payload.token, sha256)
    conn.close()
    return {"status": "ok", "item": item}

@app.delete("/das/manual/{token}")
def descartar_das_manual(token: str, sessao: dict = Depends(exigir_admin)):
    if not _TOKEN_DAS_RE.match(token or ""):
        raise HTTPException(status_code=400, detail="Identificador de arquivo inválido.")
    conn = conectar_db()
    usado = conn.execute("SELECT 1 FROM das_guias WHERE arquivo_nome = ?", (token,)).fetchone()
    conn.close()
    if not usado:
        (UPLOAD_DAS_DIR / token).unlink(missing_ok=True)
    return {"status": "ok"}

@app.get("/das")
def listar_das(ano: Optional[int] = None, sessao: dict = Depends(obter_sessao)):
    conn = conectar_db()
    rows = conn.execute(
        "SELECT * FROM das_guias ORDER BY competencia_ano DESC, competencia_mes DESC, vencimento DESC"
    ).fetchall()
    conn.close()
    itens = [row_das(r) for r in rows]
    if ano:
        itens = [i for i in itens if i["competenciaAno"] == ano]
    return {"status": "ok", "guias": itens}

class DasAtualizarPayload(BaseModel):
    status: Optional[str] = None
    dataPagamento: Optional[str] = None
    valorPago: Optional[float] = None
    observacao: Optional[str] = None
    competenciaMes: Optional[int] = None
    competenciaAno: Optional[int] = None
    vencimento: Optional[str] = None
    valor: Optional[float] = None

@app.patch("/das/{item_id}")
def atualizar_das(item_id: str, payload: DasAtualizarPayload, sessao: dict = Depends(exigir_admin)):
    conn = conectar_db()
    row = conn.execute("SELECT * FROM das_guias WHERE id = ?", (item_id,)).fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Guia não encontrada.")
    campos = {}
    if payload.status is not None:
        if payload.status not in ("em_aberto", "pago"):
            conn.close()
            raise HTTPException(status_code=400, detail="Status inválido.")
        campos["status"] = payload.status
    mapa = {"dataPagamento": "data_pagamento", "valorPago": "valor_pago", "observacao": "observacao",
            "competenciaMes": "competencia_mes", "competenciaAno": "competencia_ano",
            "vencimento": "vencimento", "valor": "valor"}
    for chave, coluna in mapa.items():
        valor = getattr(payload, chave)
        if valor is not None:
            campos[coluna] = valor
    if campos:
        sets = ", ".join(f"{c} = ?" for c in campos)
        conn.execute(f"UPDATE das_guias SET {sets} WHERE id = ?", (*campos.values(), item_id))
        conn.commit()
    item = row_das(conn.execute("SELECT * FROM das_guias WHERE id = ?", (item_id,)).fetchone())
    conn.close()
    return {"status": "ok", "item": item}

@app.get("/das/{item_id}/arquivo")
def arquivo_das(item_id: str, baixar: bool = False, sessao: dict = Depends(obter_sessao)):
    conn = conectar_db()
    row = conn.execute("SELECT * FROM das_guias WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    if not row or not row["arquivo_nome"]:
        raise HTTPException(status_code=404, detail="Arquivo não encontrado")
    caminho = UPLOAD_DAS_DIR / row["arquivo_nome"]
    if not caminho.exists():
        raise HTTPException(status_code=404, detail="Arquivo não encontrado no disco")
    mes, ano = row["competencia_mes"] or 0, row["competencia_ano"] or 0
    nome = f"DAS {mes:02d}-{ano}.pdf"
    if baixar:
        return FileResponse(caminho, media_type="application/pdf", filename=nome)
    return FileResponse(caminho, media_type="application/pdf",
                        headers={"Content-Disposition": f'inline; filename="{nome}"'})

@app.delete("/das/{item_id}")
def excluir_das(item_id: str, sessao: dict = Depends(exigir_admin)):
    conn = conectar_db()
    row = conn.execute("SELECT * FROM das_guias WHERE id = ?", (item_id,)).fetchone()
    if row and row["arquivo_nome"]:
        (UPLOAD_DAS_DIR / row["arquivo_nome"]).unlink(missing_ok=True)
    conn.execute("DELETE FROM das_guias WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    return {"status": "ok", "id": item_id}

# ===== SERVE STATIC FILES (AT THE END!) =====
static_dir = Path(__file__).parent / "static"
if static_dir.exists():
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="static")