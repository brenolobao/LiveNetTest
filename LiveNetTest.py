#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
==============================================================================
 DIAGNOSTICO DE REDE - Windows (Dashboard AO VIVO / Versao Simplificada)
==============================================================================
Versao enxuta do dashboard em tempo real. Diferencas em relacao a versao
completa (diagnostico_rede_live.py):

  - Grafico historico de Download/Upload (nao so numeros nos cartoes).
  - Secao "Computador" mostra APENAS o uso de memoria RAM.
  - REMOVIDO: traceroute, varredura de dispositivos na rede local (ARP) e
    estatisticas de trafego da interface de rede.

Uso:
    pip install -r requirements_live.txt
    python diagnostico_rede_live_simples.py

    Parametros opcionais:
      --porta 8899
      --intervalo-rapido 5         (segundos entre medicoes de ping)
      --intervalo-completo 60      (segundos entre ciclo de download/upload/etc)
      --sem-navegador

    Acesse: http://localhost:8899
    Para encerrar: CTRL+C
==============================================================================
"""

import os
import re
import sys
import json
import time
import socket
import logging
import platform
import argparse
import threading
import subprocess
import webbrowser
import datetime as dt
from pathlib import Path
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ------------------------------------------------------------------------
# Verificacao amigavel de dependencias
# ------------------------------------------------------------------------
REQUIRED_PACKAGES = {"psutil": "psutil", "requests": "requests"}
_missing = []
for _mod, _pip_name in REQUIRED_PACKAGES.items():
    try:
        __import__(_mod)
    except ImportError:
        _missing.append(_pip_name)

if _missing:
    print("As seguintes dependencias nao foram encontradas:")
    for pkg in _missing:
        print(f"  - {pkg}")
    print("\nInstale com:\n    pip install -r requirements_live.txt\n")
    sys.exit(1)

import psutil
import requests


# ==========================================================================
# CONFIGURACOES / ARGUMENTOS DE LINHA DE COMANDO
# ==========================================================================
parser_cli = argparse.ArgumentParser(description="Dashboard simplificado de diagnostico de rede em tempo real")
parser_cli.add_argument("--porta", type=int, default=8899, help="Porta do servidor local (padrao: 8899)")
parser_cli.add_argument("--intervalo-rapido", type=int, default=5, help="Segundos entre medicoes de ping (padrao: 5)")
parser_cli.add_argument("--intervalo-completo", type=int, default=60, help="Segundos entre ciclos completos (padrao: 60)")
parser_cli.add_argument("--sem-navegador", action="store_true", help="Nao abrir o navegador automaticamente")
ARGS = parser_cli.parse_args()

PORTA_SERVIDOR = ARGS.porta
INTERVALO_RAPIDO_SEGUNDOS = max(2, ARGS.intervalo_rapido)
INTERVALO_COMPLETO_SEGUNDOS = max(15, ARGS.intervalo_completo)
ABRIR_NAVEGADOR = not ARGS.sem_navegador

HISTORICO_MAX_PONTOS_PING = 150       # ~12 min de historico com intervalo padrao de 5s
HISTORICO_MAX_PONTOS_VELOCIDADE = 120  # ~2h de historico com intervalo padrao de 60s

PING_ALVOS = {
    "Google DNS (8.8.8.8)": "8.8.8.8",
    "Cloudflare DNS (1.1.1.1)": "1.1.1.1",
}

TAMANHO_MAX_DOWNLOAD_MB = 20
URLS_TESTE_DOWNLOAD = [
    "https://speed.cloudflare.com/__down?bytes=25000000",
    "https://proof.ovh.net/files/10Mb.dat",
    "http://ipv4.download.thinkbroadband.com/20MB.zip",
    "https://speed.hetzner.de/100MB.bin",
]
URLS_TESTE_UPLOAD = [
    "https://speed.cloudflare.com/__up",
    "https://httpbin.org/post",
    "https://postman-echo.com/post",
]

BASE_DIR = Path.cwd()
LOG_FILE = BASE_DIR / f"diagnostico_live_log_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"


# ==========================================================================
# LOG DE EXECUCAO (thread-safe, com buffer limitado para a pagina web)
# ==========================================================================
logger = logging.getLogger("diagnostico_rede_live_simples")
logger.setLevel(logging.DEBUG)
_file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
_file_handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
logger.addHandler(_file_handler)

LOG_LOCK = threading.RLock()
LOG_BUFFER = deque(maxlen=300)


def log_evento(msg, nivel="INFO"):
    hora = dt.datetime.now().strftime("%H:%M:%S")
    linha = f"[{hora}] {nivel}: {msg}"
    with LOG_LOCK:
        LOG_BUFFER.append(linha)
    if nivel == "ERRO":
        logger.error(msg)
    elif nivel == "AVISO":
        logger.warning(msg)
    else:
        logger.info(msg)
    print(linha)


def executar_comando(comando, timeout=15):
    try:
        resultado = subprocess.run(
            comando, shell=True, capture_output=True, text=True,
            timeout=timeout, encoding="cp850", errors="ignore",
        )
        return resultado.stdout or ""
    except Exception as exc:
        log_evento(f"Falha ao executar comando '{comando}': {exc}", "ERRO")
        return ""


# ==========================================================================
# ESTADO GLOBAL COMPARTILHADO (protegido por lock)
# ==========================================================================
ESTADO_LOCK = threading.RLock()
ESTADO = {
    "iniciado_em": dt.datetime.now().isoformat(),
    "ultima_atualizacao_completa": None,
    "ultima_atualizacao_rapida": None,
    "ciclo_completo_em_andamento": False,
    "intervalo_rapido_s": INTERVALO_RAPIDO_SEGUNDOS,
    "intervalo_completo_s": INTERVALO_COMPLETO_SEGUNDOS,
    "contexto": {
        "memoria": {},
        "info_rede": {},
        "info_internet": {},
        "conectividade": {"pings": {}, "download_mbps": None, "upload_mbps": None},
        "dns": {},
    },
    "historico_ping": {nome: deque(maxlen=HISTORICO_MAX_PONTOS_PING) for nome in PING_ALVOS},
    "historico_velocidade": deque(maxlen=HISTORICO_MAX_PONTOS_VELOCIDADE),
}

EVENTO_PARAR = threading.Event()


# ==========================================================================
# 1. MEMORIA RAM (unica info do "computador" nesta versao simplificada)
# ==========================================================================
def coletar_memoria():
    dados = {}
    try:
        mem = psutil.virtual_memory()
        dados["Memoria RAM total"] = f"{mem.total / (1024**3):.2f} GB"
        dados["Memoria RAM usada"] = f"{(mem.total - mem.available) / (1024**3):.2f} GB"
        dados["Memoria RAM disponivel"] = f"{mem.available / (1024**3):.2f} GB"
        dados["Memoria RAM em uso"] = f"{mem.percent}%"
    except Exception as exc:
        log_evento(f"Erro ao coletar uso de memoria: {exc}", "ERRO")
    return dados


# ==========================================================================
# 2. INFORMACOES DA REDE
# ==========================================================================
def _parse_ipconfig_all():
    saida = executar_comando("ipconfig /all")
    adaptadores = {}
    adaptador_atual = None
    for linha in saida.splitlines():
        linha_bruta = linha
        linha = linha.rstrip()
        if not linha.strip():
            continue
        if not linha_bruta.startswith(" ") and linha.strip().endswith(":"):
            adaptador_atual = linha.strip().rstrip(":")
            adaptadores[adaptador_atual] = {}
            continue
        if adaptador_atual is None or ":" not in linha:
            continue
        chave, _, valor = linha.strip().partition(":")
        chave, valor = chave.strip(), valor.strip()
        if not chave:
            continue
        destino = adaptadores[adaptador_atual]
        if chave in destino:
            if isinstance(destino[chave], list):
                destino[chave].append(valor)
            else:
                destino[chave] = [destino[chave], valor]
        else:
            destino[chave] = valor
    return adaptadores


def _identificar_adaptador_ativo(adaptadores):
    for nome, info in adaptadores.items():
        tem_ipv4 = any("ipv4" in k.lower() for k in info.keys())
        tem_gateway = any(("gateway" in k.lower() or "padrao" in k.lower())
                           and str(v).strip() not in ("", "::") for k, v in info.items())
        if tem_ipv4 and tem_gateway:
            return nome, info
    for nome, info in adaptadores.items():
        if any("ipv4" in k.lower() for k in info.keys()):
            return nome, info
    return (None, {})


def _extrair_valor(info, *chaves_possiveis):
    for k, v in info.items():
        for alvo in chaves_possiveis:
            if alvo.lower() in k.lower():
                return ", ".join(v) if isinstance(v, list) else v
    return "Nao disponivel"


def coletar_info_wifi():
    dados = {}
    saida = executar_comando("netsh wlan show interfaces")
    if not saida.strip():
        return dados
    for linha in saida.splitlines():
        if ":" not in linha:
            continue
        chave, _, valor = linha.strip().partition(":")
        chave, valor = chave.strip().lower(), valor.strip()
        if "ssid" in chave and "bssid" not in chave:
            dados["SSID"] = valor
        elif "bssid" in chave:
            dados["BSSID"] = valor
        elif "sinal" in chave or "signal" in chave:
            dados["Sinal"] = valor
    return dados


def coletar_info_rede():
    dados = {}
    try:
        adaptadores = _parse_ipconfig_all()
        nome_adaptador, info_adaptador = _identificar_adaptador_ativo(adaptadores)
        dados["Nome da interface"] = nome_adaptador or "Nao identificada"
        dados["IPv4"] = _extrair_valor(info_adaptador, "ipv4")
        dados["Mascara de sub-rede"] = _extrair_valor(info_adaptador, "mascara", "subnet mask")
        dados["Gateway padrao"] = _extrair_valor(info_adaptador, "gateway")
        dados["Servidores DNS"] = _extrair_valor(info_adaptador, "dns")
        dados.update(coletar_info_wifi())
        try:
            stats = psutil.net_if_stats()
            for nome_if, st in stats.items():
                if nome_adaptador and nome_adaptador.lower() in nome_if.lower():
                    dados["Velocidade do link"] = f"{st.speed} Mbps" if st.speed > 0 else "Nao disponivel"
                    break
        except Exception:
            pass
    except Exception as exc:
        log_evento(f"Erro ao coletar informacoes de rede: {exc}", "ERRO")
    return dados


# ==========================================================================
# 3. INFORMACOES DA INTERNET
# ==========================================================================
def coletar_info_internet():
    dados = {}
    try:
        resp = requests.get(
            "http://ip-api.com/json/?fields=status,message,country,regionName,city,isp,query",
            timeout=8)
        info = resp.json()
        if info.get("status") == "success":
            dados["IP publico"] = info.get("query", "Nao disponivel")
            dados["Operadora (ISP)"] = info.get("isp", "Nao disponivel")
            dados["Cidade"] = info.get("city", "Nao disponivel")
            dados["Estado"] = info.get("regionName", "Nao disponivel")
            dados["Pais"] = info.get("country", "Nao disponivel")
    except Exception as exc:
        log_evento(f"Erro ao consultar informacoes de internet: {exc}", "ERRO")
    return dados


# ==========================================================================
# 4. TESTES DE CONECTIVIDADE
# ==========================================================================
def _parse_tempos_ping(saida_ping):
    tempos = []
    padrao = re.compile(r"(?:tempo|time)[=<]\s*(\d+)\s*ms", re.IGNORECASE)
    for linha in saida_ping.splitlines():
        m = padrao.search(linha)
        if m:
            tempos.append(int(m.group(1)))
    return tempos


def testar_ping(alvo, quantidade=4, timeout=10):
    resultado = {"enviados": quantidade, "recebidos": 0, "perda_pct": 100.0,
                 "latencia_media_ms": None, "jitter_ms": None, "min_ms": None, "max_ms": None}
    saida = executar_comando(f"ping -n {quantidade} {alvo}", timeout=timeout)
    tempos = _parse_tempos_ping(saida)
    if tempos:
        resultado["recebidos"] = len(tempos)
        resultado["latencia_media_ms"] = round(sum(tempos) / len(tempos), 1)
        resultado["min_ms"] = min(tempos)
        resultado["max_ms"] = max(tempos)
        if len(tempos) > 1:
            diffs = [abs(tempos[i] - tempos[i - 1]) for i in range(1, len(tempos))]
            resultado["jitter_ms"] = round(sum(diffs) / len(diffs), 1)
        else:
            resultado["jitter_ms"] = 0.0
    resultado["perda_pct"] = round(100.0 * (quantidade - resultado["recebidos"]) / quantidade, 1)
    return resultado


def testar_download():
    """Mede a velocidade de download tentando uma lista de mirrors em
    sequencia, pulando para o proximo se algum falhar."""
    for url in URLS_TESTE_DOWNLOAD:
        try:
            inicio = time.time()
            total_bytes = 0
            limite_bytes = TAMANHO_MAX_DOWNLOAD_MB * 1024 * 1024
            with requests.get(url, stream=True, timeout=(5, 20)) as r:
                r.raise_for_status()
                for chunk in r.iter_content(chunk_size=1024 * 256):
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    if total_bytes >= limite_bytes:
                        break
            duracao = max(time.time() - inicio, 0.001)
            if total_bytes < 50_000:
                log_evento(f"Mirror de download '{url}' retornou poucos dados; tentando proximo.", "AVISO")
                continue
            log_evento(f"Teste de download concluido usando: {url}")
            return round((total_bytes * 8 / duracao) / 1_000_000, 2)
        except Exception as exc:
            log_evento(f"Mirror de download '{url}' falhou ({exc}); tentando proximo.", "AVISO")
            continue
    log_evento("Todos os mirrors de teste de download falharam.", "ERRO")
    return None


def testar_upload():
    tamanho = 4 * 1024 * 1024
    dados = os.urandom(tamanho)
    for url in URLS_TESTE_UPLOAD:
        try:
            inicio = time.time()
            requests.post(url, data=dados, timeout=(5, 20))
            duracao = max(time.time() - inicio, 0.001)
            log_evento(f"Teste de upload concluido usando: {url}")
            return round((tamanho * 8 / duracao) / 1_000_000, 2)
        except Exception as exc:
            log_evento(f"Endpoint de upload '{url}' falhou ({exc}); tentando proximo.", "AVISO")
            continue
    log_evento("Todos os endpoints de teste de upload falharam.", "ERRO")
    return None


def resolver_dns(dominio="www.google.com"):
    try:
        inicio = time.time()
        ip = socket.gethostbyname(dominio)
        return {"dominio": dominio, "ip_resolvido": ip,
                "tempo_ms": round((time.time() - inicio) * 1000, 1), "sucesso": True}
    except Exception:
        return {"dominio": dominio, "ip_resolvido": None, "tempo_ms": None, "sucesso": False}


# ==========================================================================
# LOOPS DE COLETA EM BACKGROUND
# ==========================================================================
def loop_rapido():
    """Roda continuamente medindo ping/jitter/perda para os alvos."""
    log_evento(f"Loop rapido iniciado (a cada {INTERVALO_RAPIDO_SEGUNDOS}s).")
    while not EVENTO_PARAR.is_set():
        inicio = time.time()
        agora_iso = dt.datetime.now().strftime("%H:%M:%S")
        for nome, alvo in PING_ALVOS.items():
            resultado = testar_ping(alvo, quantidade=4, timeout=8)
            with ESTADO_LOCK:
                ESTADO["contexto"]["conectividade"]["pings"][nome] = resultado
                ESTADO["historico_ping"][nome].append({
                    "t": agora_iso, "ms": resultado["latencia_media_ms"], "perda": resultado["perda_pct"],
                })
        with ESTADO_LOCK:
            ESTADO["ultima_atualizacao_rapida"] = dt.datetime.now().isoformat()
            mem = coletar_memoria()
            ESTADO["contexto"]["memoria"] = mem

        decorrido = time.time() - inicio
        EVENTO_PARAR.wait(max(0.5, INTERVALO_RAPIDO_SEGUNDOS - decorrido))
    log_evento("Loop rapido encerrado.")


def loop_completo():
    """Roda periodicamente: rede, internet, DNS e velocidade de download/upload."""
    log_evento(f"Loop completo iniciado (a cada {INTERVALO_COMPLETO_SEGUNDOS}s).")
    while not EVENTO_PARAR.is_set():
        inicio = time.time()
        with ESTADO_LOCK:
            ESTADO["ciclo_completo_em_andamento"] = True

        log_evento("Ciclo completo: coletando informacoes de rede e internet...")
        info_rede = coletar_info_rede()
        info_internet = coletar_info_internet()
        dns_res = resolver_dns()

        log_evento("Ciclo completo: testando velocidade de download/upload...")
        download_mbps = testar_download()
        upload_mbps = testar_upload()

        agora_iso = dt.datetime.now().strftime("%H:%M:%S")
        with ESTADO_LOCK:
            ESTADO["contexto"]["info_rede"] = info_rede
            ESTADO["contexto"]["info_internet"] = info_internet
            ESTADO["contexto"]["dns"] = dns_res
            ESTADO["contexto"]["conectividade"]["download_mbps"] = download_mbps
            ESTADO["contexto"]["conectividade"]["upload_mbps"] = upload_mbps
            ESTADO["historico_velocidade"].append({
                "t": agora_iso, "download": download_mbps, "upload": upload_mbps,
            })
            ESTADO["ultima_atualizacao_completa"] = dt.datetime.now().isoformat()
            ESTADO["ciclo_completo_em_andamento"] = False

        log_evento(f"Ciclo completo finalizado. Download: {download_mbps} Mbps / Upload: {upload_mbps} Mbps.")

        decorrido = time.time() - inicio
        EVENTO_PARAR.wait(max(1, INTERVALO_COMPLETO_SEGUNDOS - decorrido))
    log_evento("Loop completo encerrado.")


# ==========================================================================
# SERVIDOR HTTP + PAGINA HTML (DASHBOARD)
# ==========================================================================
def montar_snapshot_json():
    with ESTADO_LOCK:
        historico_ping_serializavel = {nome: list(pontos) for nome, pontos in ESTADO["historico_ping"].items()}
        historico_velocidade_serializavel = list(ESTADO["historico_velocidade"])
        with LOG_LOCK:
            log_copia = list(LOG_BUFFER)
        snapshot = {
            "iniciado_em": ESTADO["iniciado_em"],
            "ultima_atualizacao_completa": ESTADO["ultima_atualizacao_completa"],
            "ultima_atualizacao_rapida": ESTADO["ultima_atualizacao_rapida"],
            "ciclo_completo_em_andamento": ESTADO["ciclo_completo_em_andamento"],
            "intervalo_rapido_s": ESTADO["intervalo_rapido_s"],
            "intervalo_completo_s": ESTADO["intervalo_completo_s"],
            "contexto": ESTADO["contexto"],
            "historico_ping": historico_ping_serializavel,
            "historico_velocidade": historico_velocidade_serializavel,
            "log": log_copia,
        }
    return snapshot


PAGINA_HTML = r"""<!DOCTYPE html>
<html lang="pt-br">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Diagnostico de Rede - Ao Vivo (Simplificado)</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
<style>
:root {
  --azul: #2E86DE; --verde: #10AC84; --laranja: #EE5A24; --vermelho: #E74C3C;
  --escuro: #1B2631; --escuro2: #212F3C; --cinza-borda: #34495E;
  --texto-claro: #ECF0F1; --texto-suave: #95A5A6;
}
* { box-sizing: border-box; }
body { margin: 0; font-family: 'Segoe UI', Tahoma, Verdana, sans-serif; background: #16202A; color: var(--texto-claro); }
.layout { display: flex; min-height: 100vh; }
nav.sidebar { width: 230px; background: var(--escuro); padding: 1.2rem 0.8rem; position: sticky; top: 0; height: 100vh; overflow-y: auto; flex-shrink: 0; }
nav.sidebar h1 { font-size: 1.05rem; margin: 0 0 0.2rem 0.4rem; }
nav.sidebar .status { font-size: 0.75rem; color: var(--texto-suave); margin: 0 0 1.2rem 0.4rem; line-height: 1.6; }
nav.sidebar a { display: block; color: var(--texto-suave); text-decoration: none; padding: 0.55rem 0.7rem; border-radius: 6px; font-size: 0.88rem; margin-bottom: 2px; }
nav.sidebar a:hover, nav.sidebar a.ativo { background: var(--azul); color: white; }
.pulso { display: inline-block; width: 9px; height: 9px; border-radius: 50%; background: var(--verde); margin-right: 6px; animation: pulsar 1.4s infinite; }
.pulso.coletando { background: var(--laranja); }
@keyframes pulsar { 0% { opacity: 1; } 50% { opacity: 0.3; } 100% { opacity: 1; } }
main { flex: 1; padding: 2rem 2.5rem; max-width: 1050px; }
.secao { margin-bottom: 3rem; scroll-margin-top: 1rem; }
.secao h2 { font-size: 1.4rem; border-bottom: 2px solid var(--cinza-borda); padding-bottom: 0.5rem; margin-bottom: 1rem; color: white; }
.secao h3 { font-size: 1rem; color: #BDC3C7; margin-top: 1.5rem; }
.cartoes { display: flex; gap: 1rem; flex-wrap: wrap; margin-bottom: 1.5rem; }
.cartao { background: var(--escuro2); border-radius: 10px; padding: 1rem 1.4rem; flex: 1; min-width: 160px; border-left: 4px solid var(--azul); }
.cartao.verde { border-left-color: var(--verde); }
.cartao.laranja { border-left-color: var(--laranja); }
.cartao .valor { font-size: 1.6rem; font-weight: 700; color: white; }
.cartao .rotulo { font-size: 0.78rem; color: var(--texto-suave); margin-top: 0.2rem; }
table { width: 100%; border-collapse: collapse; margin-bottom: 1rem; font-size: 0.87rem; }
table.tabela-kv td { padding: 0.5rem 0.8rem; border-bottom: 1px solid #2C3E50; }
table.tabela-kv td.campo { color: #95A5A6; width: 40%; }
table.tabela-dados th, table.tabela-dados td { padding: 0.55rem 0.8rem; border-bottom: 1px solid #2C3E50; text-align: left; }
table.tabela-dados th { background: var(--escuro2); color: white; position: sticky; top: 0; }
.grafico-container { background: var(--escuro2); border-radius: 10px; padding: 1.2rem; margin-bottom: 1.5rem; max-width: 750px; }
.texto-aviso { color: var(--texto-suave); font-style: italic; }
.log-console { background: #0D1117; border-radius: 8px; padding: 1rem; font-family: Consolas, monospace; font-size: 0.78rem; max-height: 300px; overflow-y: auto; color: #7EE787; }
.log-linha { white-space: pre-wrap; margin-bottom: 2px; }
.capa { padding: 2rem 0 1rem 0; }
.capa h1 { font-size: 2rem; color: white; margin-bottom: 0.3rem; }
.capa p { color: var(--texto-suave); }
@media (max-width: 800px) {
  .layout { flex-direction: column; }
  nav.sidebar { width: 100%; height: auto; position: relative; }
  main { padding: 1.2rem; }
}
</style>
</head>
<body>
<div class="layout">
<nav class="sidebar">
  <h1>Diagnostico ao Vivo</h1>
  <p class="status" id="statusLateral">Conectando...</p>
  <a href="#resumo">Resumo</a>
  <a href="#velocidade">1. Download / Upload</a>
  <a href="#memoria">2. Memoria RAM</a>
  <a href="#rede">3. Rede Local</a>
  <a href="#internet">4. Internet</a>
  <a href="#conectividade">5. Ping / Latencia</a>
  <a href="#log">6. Log ao Vivo</a>
</nav>
<main>
  <div class="capa">
    <h1>Dashboard de Diagnostico de Rede</h1>
    <p id="capaSub">Aguardando primeira coleta de dados...</p>
  </div>

  <section class="secao" id="resumo">
    <h2>Resumo em Tempo Real</h2>
    <div class="cartoes">
      <div class="cartao verde"><div class="valor" id="cardDownload">--</div><div class="rotulo">Download (Mbps)</div></div>
      <div class="cartao"><div class="valor" id="cardUpload">--</div><div class="rotulo">Upload (Mbps)</div></div>
      <div class="cartao laranja"><div class="valor" id="cardPing">--</div><div class="rotulo">Latencia atual (ms)</div></div>
      <div class="cartao"><div class="valor" id="cardRam">--</div><div class="rotulo">RAM em uso</div></div>
    </div>
  </section>

  <section class="secao" id="velocidade">
    <h2>1. Download / Upload ao Longo do Tempo</h2>
    <div class="grafico-container">
      <canvas id="graficoVelocidade" height="90"></canvas>
    </div>
  </section>

  <section class="secao" id="memoria">
    <h2>2. Memoria RAM</h2>
    <table class="tabela-kv"><tbody id="tblMemoria"></tbody></table>
  </section>

  <section class="secao" id="rede">
    <h2>3. Informacoes da Rede Local</h2>
    <table class="tabela-kv"><tbody id="tblRede"></tbody></table>
  </section>

  <section class="secao" id="internet">
    <h2>4. Informacoes da Internet (Publicas)</h2>
    <table class="tabela-kv"><tbody id="tblInternet"></tbody></table>
  </section>

  <section class="secao" id="conectividade">
    <h2>5. Ping, Jitter e Perda de Pacotes</h2>
    <table class="tabela-dados">
      <thead><tr><th>Alvo</th><th>Media (ms)</th><th>Min (ms)</th><th>Max (ms)</th><th>Jitter (ms)</th><th>Perda (%)</th></tr></thead>
      <tbody id="tblPing"></tbody>
    </table>
    <div class="grafico-container">
      <canvas id="graficoPing" height="90"></canvas>
    </div>
    <h3>Resolucao DNS</h3>
    <p id="infoDns" class="texto-aviso">Aguardando...</p>
  </section>

  <section class="secao" id="log">
    <h2>6. Log ao Vivo</h2>
    <div class="log-console" id="logConsole"></div>
  </section>
</main>
</div>

<script>
let chartVelocidade = null;
let chartPing = null;
let ultimoTimestampCompleto = null;

function escapar(t) {
  if (t === null || t === undefined) return '';
  return String(t).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

function preencherTabelaKV(idTbody, dict) {
  const tbody = document.getElementById(idTbody);
  let html = '';
  for (const [k, v] of Object.entries(dict || {})) {
    html += `<tr><td class="campo">${escapar(k)}</td><td>${escapar(v)}</td></tr>`;
  }
  tbody.innerHTML = html || '<tr><td class="texto-aviso">Sem dados ainda</td></tr>';
}

function montarGraficoVelocidade(historico) {
  const ctx = document.getElementById('graficoVelocidade');
  const labels = historico.map(p => p.t);
  const download = historico.map(p => p.download);
  const upload = historico.map(p => p.upload);

  if (!chartVelocidade) {
    chartVelocidade = new Chart(ctx, {
      type: 'line',
      data: {
        labels,
        datasets: [
          { label: 'Download (Mbps)', data: download, borderColor: '#10AC84', backgroundColor: '#10AC84', tension: 0.3, spanGaps: true },
          { label: 'Upload (Mbps)', data: upload, borderColor: '#2E86DE', backgroundColor: '#2E86DE', tension: 0.3, spanGaps: true },
        ]
      },
      options: {
        responsive: true, animation: false,
        plugins: { title: { display: true, text: 'Velocidade de Internet ao longo do tempo' } },
        scales: { y: { beginAtZero: true, title: { display: true, text: 'Mbps' } } }
      }
    });
  } else {
    chartVelocidade.data.labels = labels;
    chartVelocidade.data.datasets[0].data = download;
    chartVelocidade.data.datasets[1].data = upload;
    chartVelocidade.update('none');
  }
}

function montarGraficoPing(historico) {
  const ctx = document.getElementById('graficoPing');
  const nomes = Object.keys(historico);
  const cores = ['#EE5A24', '#8E44AD'];

  if (!chartPing) {
    const datasets = nomes.map((nome, i) => ({
      label: nome,
      data: historico[nome].map(p => p.ms),
      borderColor: cores[i % cores.length],
      backgroundColor: cores[i % cores.length],
      tension: 0.3,
      spanGaps: true,
    }));
    chartPing = new Chart(ctx, {
      type: 'line',
      data: { labels: historico[nomes[0]] ? historico[nomes[0]].map(p => p.t) : [], datasets },
      options: {
        responsive: true, animation: false,
        plugins: { title: { display: true, text: 'Latencia ao vivo (ms)' } },
        scales: { y: { beginAtZero: true, title: { display: true, text: 'ms' } } }
      }
    });
  } else {
    chartPing.data.labels = historico[nomes[0]] ? historico[nomes[0]].map(p => p.t) : [];
    nomes.forEach((nome, i) => {
      if (chartPing.data.datasets[i]) chartPing.data.datasets[i].data = historico[nome].map(p => p.ms);
    });
    chartPing.update('none');
  }
}

async function atualizar() {
  try {
    const resp = await fetch('/api/dados?_=' + Date.now());
    const dados = await resp.json();
    const ctx = dados.contexto;

    const statusEl = document.getElementById('statusLateral');
    const coletando = dados.ciclo_completo_em_andamento;
    statusEl.innerHTML = `<span class="pulso ${coletando ? 'coletando' : ''}"></span>` +
      (coletando ? 'Coletando dados completos...' : 'Em dia') +
      `<br>Ultima coleta completa:<br>${dados.ultima_atualizacao_completa ? new Date(dados.ultima_atualizacao_completa).toLocaleTimeString('pt-BR') : 'N/D'}` +
      `<br>Ciclo rapido a cada ${dados.intervalo_rapido_s}s<br>Ciclo completo a cada ${dados.intervalo_completo_s}s`;

    document.getElementById('capaSub').textContent = 'Pagina atualizando automaticamente...';

    document.getElementById('cardDownload').textContent = ctx.conectividade.download_mbps ?? '--';
    document.getElementById('cardUpload').textContent = ctx.conectividade.upload_mbps ?? '--';
    const pings = Object.values(ctx.conectividade.pings || {});
    document.getElementById('cardPing').textContent = pings.length ? (pings[0].latencia_media_ms ?? '--') : '--';
    document.getElementById('cardRam').textContent = (ctx.memoria || {})['Memoria RAM em uso'] ?? '--';

    montarGraficoVelocidade(dados.historico_velocidade || []);
    montarGraficoPing(dados.historico_ping || {});
    preencherTabelaKV('tblMemoria', ctx.memoria);

    if (dados.ultima_atualizacao_completa !== ultimoTimestampCompleto) {
      ultimoTimestampCompleto = dados.ultima_atualizacao_completa;
      preencherTabelaKV('tblRede', ctx.info_rede);
      preencherTabelaKV('tblInternet', ctx.info_internet);
      const dns = ctx.dns || {};
      document.getElementById('infoDns').innerHTML = dns.sucesso
        ? `Dominio: <strong>${escapar(dns.dominio)}</strong> &mdash; IP: <strong>${escapar(dns.ip_resolvido)}</strong> &mdash; Tempo: <strong>${escapar(dns.tempo_ms)} ms</strong>`
        : 'Falha na resolucao DNS.';
    }

    const pingBody = document.getElementById('tblPing');
    pingBody.innerHTML = Object.entries(ctx.conectividade.pings || {}).map(([nome, r]) =>
      `<tr><td>${escapar(nome)}</td><td>${escapar(r.latencia_media_ms ?? 'N/D')}</td><td>${escapar(r.min_ms ?? 'N/D')}</td><td>${escapar(r.max_ms ?? 'N/D')}</td><td>${escapar(r.jitter_ms ?? 'N/D')}</td><td>${escapar(r.perda_pct)}</td></tr>`
    ).join('');

    const logEl = document.getElementById('logConsole');
    const rolarParaFinal = logEl.scrollTop + logEl.clientHeight >= logEl.scrollHeight - 20;
    logEl.innerHTML = (dados.log || []).map(l => `<div class="log-linha">${escapar(l)}</div>`).join('');
    if (rolarParaFinal) logEl.scrollTop = logEl.scrollHeight;

  } catch (e) {
    document.getElementById('statusLateral').innerHTML = '<span class="pulso" style="background:#E74C3C"></span>Servidor desconectado...';
    console.error(e);
  }
}

const links = document.querySelectorAll('nav.sidebar a');
const secoes = document.querySelectorAll('main .secao');
window.addEventListener('scroll', () => {
  let atual = '';
  secoes.forEach(sec => { if (sec.getBoundingClientRect().top <= 120) atual = sec.id; });
  links.forEach(a => a.classList.toggle('ativo', a.getAttribute('href') === '#' + atual));
});

atualizar();
setInterval(atualizar, 3000);
</script>
</body>
</html>
"""


class ManipuladorDashboard(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        caminho = self.path.split("?")[0]
        if caminho in ("/", "/index.html"):
            corpo = PAGINA_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)
        elif caminho == "/api/dados":
            snapshot = montar_snapshot_json()
            corpo = json.dumps(snapshot, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(corpo)))
            self.end_headers()
            self.wfile.write(corpo)
        else:
            self.send_response(404)
            self.end_headers()


# ==========================================================================
# FUNCAO PRINCIPAL
# ==========================================================================
def main():
    print("=" * 70)
    print(" DIAGNOSTICO DE REDE - Dashboard AO VIVO (Simplificado)".center(70))
    print("=" * 70)

    if platform.system().lower() != "windows":
        print("\nAVISO: este script foi projetado para Windows (ipconfig/netsh).")

    thread_rapida = threading.Thread(target=loop_rapido, daemon=True)
    thread_completa = threading.Thread(target=loop_completo, daemon=True)
    thread_rapida.start()
    thread_completa.start()

    servidor = ThreadingHTTPServer(("0.0.0.0", PORTA_SERVIDOR), ManipuladorDashboard)
    url = f"http://0.0.0.0:{PORTA_SERVIDOR}"
    print(f"\nServidor iniciado em: {url}")
    print(f"Ciclo rapido (ping): a cada {INTERVALO_RAPIDO_SEGUNDOS}s")
    print(f"Ciclo completo (download/upload/rede): a cada {INTERVALO_COMPLETO_SEGUNDOS}s")
    print(f"Log de execucao: {LOG_FILE}")
    print("\nPressione CTRL+C para encerrar.\n")

    if ABRIR_NAVEGADOR:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando...")
    finally:
        EVENTO_PARAR.set()
        servidor.shutdown()
        thread_rapida.join(timeout=3)
        thread_completa.join(timeout=3)
        print("Servidor encerrado. Ate mais!")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"\nErro inesperado: {e}")
        logger.exception("Erro inesperado na execucao principal")
        sys.exit(1)
