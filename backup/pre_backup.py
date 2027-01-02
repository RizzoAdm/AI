#!/usr/bin/env python3
"""Backup do stack de IA: junta uma cópia consistente num arquivo só, no HD interno.

Usa apenas a biblioteca padrão (python3 do sistema, sem venv e sem sudo).

  python3 pre_backup.py --simular          só confere e mostra tamanhos; não para nem grava nada
  python3 pre_backup.py                    faz a cópia (para os serviços, copia e religa)
  python3 pre_backup.py --verificar CAMINHO  confere uma cópia: o arquivo .tar ou a pasta extraída

Resultado: /mnt/hd-dados/Backup_IA/ai-stack.tar (só a última cópia boa). O restic-arquivos já
guarda o hd-dados inteiro, então leva esse arquivo para o HD externo quando o dock está ligado.
A cópia no SSD é temporária e é apagada no fim. O que fica de fora está em excecoes.txt.

O arquivo tem senhas e não é criptografado: nunca colocar numa pasta que vai para a nuvem.

Código de saída: 0 = cópia pronta | 1 = falhou | 75 = algo em uso, tente depois.
"""

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

HOME = Path.home()
EXCECOES = Path(__file__).resolve().parent / "excecoes.txt"

BASE = HOME / "backups" / "ai-stack"
PARCIAL = BASE / "ai-stack"       # cópia temporária no SSD, apagada no fim
HD = Path("/mnt/hd-dados")
DESTINO = HD / "Backup_IA"        # fora das pastas que vão para a nuvem
ARQUIVO = DESTINO / "ai-stack.tar"
TRAVA_BACKUPS = HOME / ".local/state/restic/jobs.lock"   # a mesma do restic-job.sh e do nuvem-sync.sh
RELIGAR = BASE / "religar.json"   # serviços parados por este script
HISTORICO = BASE / "historico.tsv"
RESUMO_ENVIADO = BASE / "ultimo-resumo"

# Pastas copiadas INTEIRAS (relativas à home), menos o que estiver em excecoes.txt.
PASTAS = ["Projects/AI", ".hermes", ".paperclip", ".config/systemd/user"]
PASTAS_OPCIONAIS = [".mem0", ".config/crewai", ".local/share/crewai", ".local/share/AI"]   # se existirem
SISTEMA = ["/etc/fstab", "/etc/systemd/system/ollama.service.d", "/etc/gdm3/greeter.dconf-defaults",
           "/etc/apt/sources.list.d", "/etc/apt/keyrings"]   # fontes de programas e suas chaves públicas

# Quem grava dados, na ordem de parada. Religa na ordem inversa.
SERVICOS = [
    ("systemd", "paperclipai.service"),
    ("systemd", "hermes-gateway.service"),
    ("docker", "mem0-server"),
    ("docker", "open-webui"),
]
BANCOS = ["mem0-postgres", "qdrant"]   # continuam ligados, para exportar
CONTAINERS_CONHECIDOS = {"mem0-server", "open-webui", "neo4j-mem0", *BANCOS}
VOLUMES_CONHECIDOS = {"open-webui"}
BANCOS_CRITICOS = {"state.db", "webui.db"}   # corrompidos = cópia rejeitada

QDRANT = "http://127.0.0.1:6333"
CHECAGENS_HTTP = {"mem0-server": "http://127.0.0.1:8888/docs", "open-webui": "http://127.0.0.1:8080/"}
HERMES_PROGRAMA = tuple(f"{HOME}/{p}" for p in (
    ".hermes/tools/", ".hermes/installs/", "Projects/AI/ai-agents/hermes-agent/.hermes/bin/"))
PAPERCLIP_PID = ".paperclip/instances/default/db/postmaster.pid"

ESPERA_OCUPADO_S = 600
ESPERA_RELIGAR_S = 120
FOLGA_GB = 10
DIAS_ENTRE_RESUMOS = 7

avisos = []


class Falha(Exception):
    """Erro que invalida a cópia."""


class Ocupado(Falha):
    """Algo em uso; não é defeito."""


def log(texto):
    print(f"[{dt.datetime.now():%H:%M:%S}] {texto}", flush=True)


def avisar(texto):
    avisos.append(texto)
    log(f"AVISO: {texto}")


def rodar(cmd, ok=(0,), **opcoes):
    """Roda um comando e devolve a saída. Código fora de `ok` vira Falha."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", **opcoes)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise Falha(f"{cmd[0]}: {type(e).__name__}") from e
    if r.returncode not in ok:
        raise Falha(f"{' '.join(map(str, cmd[:4]))}: código {r.returncode}: {(r.stdout[-300:] + r.stderr[-600:]).strip()}")
    return r.stdout


def gb(n):
    return f"{n / 1e9:.2f} GB"


# ---------------------------------------------------------------- serviços

def ligado(tipo, nome):
    if tipo == "systemd":
        estado = rodar(["systemctl", "--user", "is-active", nome], ok=range(256)).strip()
        return estado in ("active", "activating", "reloading")
    return rodar(["docker", "inspect", "-f", "{{.State.Running}}", nome]).strip() == "true"


def parar(tipo, nome):
    log(f"Parando {nome}")
    if tipo == "systemd":
        rodar(["systemctl", "--user", "stop", nome])
    else:
        rodar(["docker", "stop", "-t", "30", nome])
    if ligado(tipo, nome):
        raise Falha(f"{nome} não parou")


def ligar(tipo, nome):
    log(f"Religando {nome}")
    if tipo == "systemd":
        rodar(["systemctl", "--user", "start", nome])
    else:
        rodar(["docker", "start", nome])


def responde(nome):
    url = CHECAGENS_HTTP.get(nome)
    if not url:
        return True
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status == 200
    except OSError:
        return False


def religar_tudo():
    """Religa o que está em religar.json. Um erro não impede os outros. Devolve quem não voltou."""
    if not RELIGAR.exists():
        return []
    lista = json.loads(RELIGAR.read_text())
    for tipo, nome in reversed(lista):
        try:
            ligar(tipo, nome)
        except Falha as e:
            log(f"ERRO ao religar: {e}")
    limite = time.monotonic() + ESPERA_RELIGAR_S
    faltam = lista
    while True:
        ainda = []
        for tipo, nome in faltam:
            try:
                if not (ligado(tipo, nome) and responde(nome)):
                    ainda.append([tipo, nome])
            except Falha:
                ainda.append([tipo, nome])
        faltam = ainda
        if not faltam or time.monotonic() > limite:
            break
        time.sleep(3)
    if faltam:
        RELIGAR.write_text(json.dumps(faltam))   # a próxima execução tenta de novo
    else:
        RELIGAR.unlink()
    return [nome for _, nome in faltam]


def em_uso():
    """O que não deve ser interrompido agora: Crew, Hermes aberto, relatório do Mem0."""
    achados = []
    for pasta in Path("/proc").glob("[0-9]*"):
        try:
            args = (pasta / "cmdline").read_bytes().decode(errors="replace").split("\0")
            grupo = (pasta / "cgroup").read_text()
        except OSError:
            continue
        programa = os.path.basename(args[0])
        if programa.startswith("python") and any(a.endswith("run_crew.py") for a in args[1:]):
            achados.append("Crew trabalhando")
        elif any(a.startswith(HERMES_PROGRAMA) for a in args[:4]) and "hermes-gateway.service" not in grupo:
            achados.append(f"Hermes aberto fora do Telegram (processo {pasta.name})")
    if ligado("systemd", "mem0-report.service"):
        achados.append("relatório do Mem0 rodando")
    return sorted(set(achados))


def esperar_livre():
    limite = time.monotonic() + ESPERA_OCUPADO_S
    while achados := em_uso():
        if time.monotonic() > limite:
            raise Ocupado("em uso: " + "; ".join(achados))
        log("Esperando: " + "; ".join(achados))
        time.sleep(20)


# ---------------------------------------------------------------- conferências

def excecoes_open_webui():
    linhas = (l.strip() for l in EXCECOES.read_text().splitlines())
    return [l.strip("/").removeprefix("open-webui/") for l in linhas if l.startswith("/open-webui/")]


def comando_rsync(*extras):
    return ["rsync", "-aR", "--no-specials", "--no-devices", f"--exclude-from={EXCECOES}", *extras,
            *[p for p in PASTAS + PASTAS_OPCIONAIS if (HOME / p).exists()]]


def listar_arquivos():
    """O que o rsync copiaria: [(tamanho, caminho relativo à home)]. Não grava nada."""
    saida = rodar(comando_rsync("-n", "-8", "--out-format=%l\t%n") + [f"{BASE}/simulacao/"],
                  ok=(0, 23, 24), cwd=HOME)
    itens = []
    for linha in saida.splitlines():
        tamanho, _, nome = linha.partition("\t")
        if tamanho.isdigit() and not nome.endswith("/"):
            itens.append((int(tamanho), nome))
    return itens


def ilegivel(caminho):
    """True se o arquivo existe e não dá para ler. Arquivo que sumiu depois da listagem não é erro:
    o SQLite cria e apaga os .db-wal e .db-shm sozinho enquanto os serviços estão ligados."""
    try:
        with open(caminho, "rb"):
            return False
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def conferir():
    """Tudo o que dá para conferir sem parar nada. Devolve (arquivos, bytes estimados)."""
    if os.geteuid() == 0:
        raise Falha("rode com o seu usuário, sem sudo")
    for programa in ("rsync", "docker", "systemctl", "tar", "sha256sum"):
        if not shutil.which(programa):
            raise Falha(f"programa não encontrado: {programa}")
    if not EXCECOES.is_file():
        raise Falha(f"lista de exceções não encontrada: {EXCECOES}")
    for pasta in PASTAS:
        if not (HOME / pasta).exists():
            raise Falha(f"pasta não encontrada: ~/{pasta}")
    for nome in BANCOS:
        if not ligado("docker", nome):
            raise Falha(f"o container {nome} precisa estar ligado para exportar os dados")
    for tipo, nome in SERVICOS:
        log(f"{nome}: {'ligado' if ligado(tipo, nome) else 'parado (vai continuar parado)'}")

    # Serviço novo que ninguém lembrou de incluir aqui
    containers = [l.split() for l in rodar(["docker", "ps", "-a", "--format", "{{.Names}} {{.Image}}"]).splitlines()]
    novos = {c[0] for c in containers if c[-1] != "hello-world"} - CONTAINERS_CONHECIDOS   # hello-world é só teste
    volumes = {v for v in rodar(["docker", "volume", "ls", "-q"]).split() if len(v) != 64} - VOLUMES_CONHECIDOS
    if novos:
        avisar(f"containers que este backup não conhece: {', '.join(sorted(novos))}")
    if volumes:
        avisar(f"volumes Docker que este backup não conhece: {', '.join(sorted(volumes))}")

    arquivos = listar_arquivos()
    sem_leitura = [n for _, n in arquivos
                   if "\\#" not in n and not os.path.islink(HOME / n) and ilegivel(HOME / n)]
    if sem_leitura:
        raise Falha(f"{len(sem_leitura)} arquivo(s) sem permissão de leitura, ex.: {', '.join(sem_leitura[:5])}")

    webui = 0
    if ligado("docker", "open-webui"):
        saida = rodar(["docker", "exec", "open-webui", "du", "-sk", "/app/backend/data"], ok=(0, 1))
        webui = int(saida.split()[0]) * 1024 if saida.strip() else 0
    total = sum(t for t, _ in arquivos) + webui
    if not HD.is_mount():
        raise Falha(f"{HD} não está montado")
    log(f"Estimativa: {gb(total)} (Open WebUI: {gb(webui)})")
    for nome, lugar in (("SSD", HOME), (str(HD), HD)):
        livre = shutil.disk_usage(lugar).free
        precisa = total * 1.2 + FOLGA_GB * 1e9
        log(f"Livre em {nome}: {gb(livre)}")
        if livre < precisa:
            raise Falha(f"pouco espaço em {nome}: livre {gb(livre)}, preciso de {gb(precisa)}")
    return arquivos, total


def simular():
    arquivos, _ = conferir()
    por_pasta = Counter()
    for tamanho, nome in arquivos:
        por_pasta["/".join(nome.split("/")[:4])] += tamanho
    print("\nMaiores itens que ENTRARIAM na cópia:")
    for nome, tamanho in por_pasta.most_common(25):
        print(f"  {gb(tamanho):>12}  ~/{nome}")
    uso = em_uso()
    print("\nEm uso agora: " + ("; ".join(uso) if uso else "nada"))
    print("Simulação terminada: nada foi parado nem gravado.")


# ---------------------------------------------------------------- cópias

def exportar_postgres(destino):
    log("Exportando o Postgres do Mem0")
    arquivo = destino / "mem0-postgres.sql"
    with arquivo.open("wb") as saida:
        r = subprocess.run(["docker", "exec", "mem0-postgres", "sh", "-c",
                            'exec pg_dumpall -U "${POSTGRES_USER:-postgres}"'],
                           stdout=saida, stderr=subprocess.PIPE)
    if r.returncode:
        raise Falha(f"pg_dumpall: {r.stderr.decode(errors='replace').strip()[-600:]}")
    with arquivo.open("rb") as f:
        f.seek(max(0, arquivo.stat().st_size - 2000))
        if b"database cluster dump complete" not in f.read():
            raise Falha("o dump do Postgres saiu incompleto")


def qdrant(metodo, caminho, corpo=None):
    dados = json.dumps(corpo).encode() if corpo is not None else None
    pedido = urllib.request.Request(QDRANT + caminho, data=dados, method=metodo,
                                    headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(pedido, timeout=600) as r:
        return json.load(r)["result"]


def exportar_qdrant(destino):
    pasta = destino / "qdrant"
    pasta.mkdir()
    contagem = {}
    for item in qdrant("GET", "/collections")["collections"]:
        nome = item["name"]
        log(f"Snapshot do Qdrant: {nome}")
        url = "/collections/" + urllib.parse.quote(nome, safe="")
        contagem[nome] = qdrant("POST", f"{url}/points/count", {"exact": True})["count"]
        snap = qdrant("POST", f"{url}/snapshots?wait=true")
        snap_url = f"{url}/snapshots/{urllib.parse.quote(snap['name'], safe='')}"
        try:
            soma = hashlib.sha256()
            with urllib.request.urlopen(QDRANT + snap_url, timeout=600) as r, \
                    (pasta / f"{nome}.snapshot").open("wb") as f:
                while bloco := r.read(1 << 20):
                    soma.update(bloco)
                    f.write(bloco)
            if snap.get("checksum") and snap["checksum"] != soma.hexdigest():
                raise Falha(f"snapshot do Qdrant chegou corrompido: {nome}")
        finally:
            qdrant("DELETE", f"{snap_url}?wait=true")   # não acumular dentro do container
    (pasta / "contagem.json").write_text(json.dumps(contagem, indent=2))
    if not contagem:
        avisar("o Qdrant não tem nenhuma collection")


def copiar_pastas():
    log("Copiando as pastas (repo, Hermes, Paperclip, units do systemd)")
    if (HOME / PAPERCLIP_PID).exists():
        raise Falha("o banco do Paperclip ainda está aberto (postmaster.pid)")
    destino = PARCIAL / "casa"
    destino.mkdir()
    rodar(comando_rsync() + [f"{destino}/"], cwd=HOME)


def copiar_open_webui():
    log("Copiando os dados do Open WebUI")
    destino = PARCIAL / "open-webui"
    destino.mkdir()
    fora = [f"--exclude=data/{e}" for e in excecoes_open_webui()]
    with tempfile.TemporaryFile() as erros:
        origem = subprocess.Popen(["docker", "cp", "open-webui:/app/backend/data", "-"],
                                  stdout=subprocess.PIPE, stderr=erros)
        tar = subprocess.run(["tar", "-x", "-C", destino, "--strip-components=1", "--anchored", *fora],
                             stdin=origem.stdout, stderr=erros)
        origem.stdout.close()
        if origem.wait() or tar.returncode:
            erros.seek(0)
            raise Falha(f"cópia do Open WebUI: {erros.read().decode(errors='replace')[-600:]}")
    if not (destino / "webui.db").is_file():
        raise Falha("a cópia do Open WebUI veio sem o webui.db")
    # A chave secreta fica dentro do container, fora do volume
    try:
        rodar(["docker", "cp", "open-webui:/app/backend/.webui_secret_key",
               str(PARCIAL / "exportacoes" / "open-webui-secret-key")])
    except Falha as e:
        avisar(f"não copiei a chave secreta do Open WebUI: {e}")


def copiar_sistema():
    destino = PARCIAL / "sistema"
    destino.mkdir()
    for caminho in map(Path, SISTEMA):
        alvo = destino / caminho.relative_to("/")
        alvo.parent.mkdir(parents=True, exist_ok=True)
        try:
            if caminho.is_dir():
                shutil.copytree(caminho, alvo)
            else:
                shutil.copy2(caminho, alvo)
        except OSError as e:
            avisar(f"não copiei {caminho}: {type(e).__name__}")


LISTAR_PACOTES = ("import importlib.metadata as m;"
                  "print('\\n'.join(sorted({f\"{d.metadata['Name']}=={d.version}\" for d in m.distributions()})))")


def gerar_manifestos():
    """Listas para reinstalar o que não é copiado. Um item que falha vira aviso."""
    log("Gerando os manifestos")
    pasta = PARCIAL / "manifestos"
    pasta.mkdir()

    def salvar(nome, cmd):
        try:
            (pasta / nome).write_text(rodar(cmd, timeout=120))
        except Falha as e:
            avisar(f"manifesto {nome}: {e}")

    salvar("ollama-list.txt", ["ollama", "list"])
    salvar("docker-ps.txt", ["docker", "ps", "-a", "--no-trunc"])
    salvar("docker-imagens.txt", ["docker", "images", "--digests"])
    salvar("docker-inspect.json", ["docker", "inspect",
                                   *rodar(["docker", "ps", "-aq"]).split()])
    salvar("apt-manual.txt", ["apt-mark", "showmanual"])
    salvar("programas-local-bin.txt", ["ls", "-l", str(HOME / ".local/bin")])
    salvar("ubuntu.txt", ["cat", "/etc/os-release"])
    salvar("nvidia.txt", ["nvidia-smi"])
    salvar("hermes-version.txt", [str(HOME / ".local/bin/hermes"), "--version"])
    salvar("paperclip-version.txt", [str(HOME / ".local/bin/paperclipai"), "--version"])

    modelos = pasta / "modelfiles"
    modelos.mkdir()
    try:
        for linha in rodar(["ollama", "list"], timeout=60).splitlines()[1:]:
            if linha.strip():
                modelo = linha.split()[0]
                salvar(f"modelfiles/{modelo.replace('/', '_').replace(':', '_')}.Modelfile",
                       ["ollama", "show", "--modelfile", modelo])
    except Falha:
        pass   # o aviso já saiu em ollama-list.txt

    nos = HOME / ".nvm/versions/node"
    (pasta / "node.txt").write_text("\n".join(sorted(p.name for p in nos.glob("*"))) + "\n")

    agentes = HOME / "Projects/AI"
    commits = []
    for repo in (agentes, agentes / "ai-agents/hermes-agent", agentes / "ai-agents/mem0-server-src"):
        if (repo / ".git").exists():
            commit = rodar(["git", "-C", str(repo), "log", "-1", "--format=%H %ci"], ok=range(256)).strip()
            commits.append(f"{repo.relative_to(HOME)}\t{commit}")
    (pasta / "git-commits.txt").write_text("\n".join(commits) + "\n")

    for raiz, dirs, nomes in os.walk(agentes):
        dirs[:] = [d for d in dirs if d not in ("node_modules", ".git", "postgres-data", "storage")]
        if "pyvenv.cfg" in nomes:
            dirs.clear()
            nome = "_".join(Path(raiz).relative_to(agentes).parts)
            salvar(f"pip-{nome}.txt", [f"{raiz}/bin/python", "-I", "-c", LISTAR_PACOTES])


# ---------------------------------------------------------------- verificação

def verificar_sqlite(pasta):
    """Abre uma cópia temporária de cada banco SQLite e roda quick_check."""
    ruins = []
    total = 0
    for raiz, _, nomes in os.walk(pasta):
        for nome in nomes:
            arq = Path(raiz) / nome
            if arq.is_symlink() or not arq.is_file():
                continue
            with arq.open("rb") as f:
                if f.read(16) != b"SQLite format 3\0":
                    continue
            total += 1
            with tempfile.TemporaryDirectory(dir=BASE if BASE.is_dir() else None) as tmp:
                shutil.copyfile(arq, f"{tmp}/{nome}")
                wal = Path(f"{arq}-wal")
                if wal.exists():
                    shutil.copyfile(wal, f"{tmp}/{nome}-wal")
                con = sqlite3.connect(f"{tmp}/{nome}")
                try:
                    resultado = con.execute("PRAGMA quick_check").fetchone()[0]
                except sqlite3.Error as e:
                    resultado = str(e)
                finally:
                    con.close()
            if resultado != "ok":
                ruins.append((arq.relative_to(pasta), resultado))
    log(f"Bancos SQLite conferidos: {total}, com problema: {len(ruins)}")
    criticos = [str(a) for a, _ in ruins if a.name in BANCOS_CRITICOS]
    for arq, motivo in ruins:
        if str(arq) not in criticos:
            avisar(f"SQLite com problema: {arq}: {motivo}")
    if criticos:
        raise Falha(f"banco corrompido na cópia: {', '.join(criticos)}")


def gravar_somas():
    log("Calculando as somas de verificação")
    with (PARCIAL / "SHA256SUMS").open("wb") as saida:
        achar = subprocess.Popen(["find", ".", "-type", "f", "!", "-path", "./SHA256SUMS", "-print0"],
                                 cwd=PARCIAL, stdout=subprocess.PIPE)
        somar = subprocess.run(["xargs", "-0", "sha256sum", "--"], cwd=PARCIAL, stdin=achar.stdout, stdout=saida)
        achar.stdout.close()
        if achar.wait() or somar.returncode:
            raise Falha("não consegui calcular as somas de verificação")


def somar_arquivo(caminho):
    with caminho.open("rb") as f:
        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)   # ler do disco, não da memória
        return hashlib.file_digest(f, "sha256").hexdigest()


def gravar_no_hd():
    """Junta a cópia num .tar no HD, relê do disco e só então troca o arquivo antigo pelo novo."""
    log(f"Gravando em {ARQUIVO}")
    DESTINO.mkdir(exist_ok=True)
    novo = DESTINO / "ai-stack.tar.parcial"
    soma = hashlib.sha256()
    try:
        # Sem compactar: o restic já compacta, e assim só guarda de novo o que mudou
        with tempfile.TemporaryFile() as erros, novo.open("wb") as saida:
            tar = subprocess.Popen(["tar", "-c", "--sort=name", "-C", BASE, PARCIAL.name],
                                   stdout=subprocess.PIPE, stderr=erros)
            while bloco := tar.stdout.read(1 << 20):
                soma.update(bloco)
                saida.write(bloco)
            if tar.wait():
                erros.seek(0)
                raise Falha(f"tar: {erros.read().decode(errors='replace')[-600:]}")
            saida.flush()
            os.fsync(saida.fileno())
        log("Relendo o arquivo do HD para conferir")
        if somar_arquivo(novo) != soma.hexdigest():
            raise Falha("o arquivo gravado no HD não confere com a cópia")
        novo.replace(ARQUIVO)
    finally:
        novo.unlink(missing_ok=True)
    return ARQUIVO.stat().st_size


def verificar(caminho):
    """Confere uma cópia. Um .tar é extraído numa pasta temporária do SSD, apagada no fim."""
    if caminho.is_dir():
        return verificar_pasta(caminho)
    if not caminho.is_file():
        raise Falha(f"não encontrei {caminho}")
    BASE.mkdir(parents=True, exist_ok=True)
    BASE.chmod(0o700)
    with tempfile.TemporaryDirectory(prefix="verificar-", dir=BASE) as tmp:
        log("Extraindo numa pasta temporária")
        rodar(["tar", "-x", "-f", str(caminho), "-C", tmp])
        verificar_pasta(Path(tmp) / PARCIAL.name)


def verificar_pasta(pasta):
    """Confere uma cópia extraída: todos os arquivos, os SQLite e o dump."""
    if not (pasta / "SHA256SUMS").is_file():
        raise Falha(f"não achei SHA256SUMS em {pasta}")
    log("Conferindo os arquivos, um por um")
    rodar(["sha256sum", "--check", "--quiet", "--strict", "SHA256SUMS"], cwd=pasta)
    verificar_sqlite(pasta)
    for obrigatorio in ("exportacoes/mem0-postgres.sql", "exportacoes/qdrant/contagem.json",
                        "open-webui/webui.db", "casa/.hermes/config.yaml", "casa/.hermes/.env",
                        "casa/.paperclip/instances/default/db/PG_VERSION",
                        "casa/Projects/AI/ai-agents/mem0-server/.env"):
        if not (pasta / obrigatorio).is_file():
            raise Falha(f"falta na cópia: {obrigatorio}")
    print("Collections do Qdrant e memórias: "
          + (pasta / "exportacoes/qdrant/contagem.json").read_text())
    log("Cópia íntegra")


# ---------------------------------------------------------------- avisos

def telegram(texto):
    """Usa o bot do Hermes. O token é lido do .env e nunca vai para a tela nem para um comando."""
    try:
        env = {}
        for linha in (HOME / ".hermes/.env").read_text().splitlines():
            chave, igual, valor = linha.partition("=")
            if igual:
                env[chave.strip()] = valor.strip().strip("'\"")
        dados = urllib.parse.urlencode({"chat_id": env["TELEGRAM_ALLOWED_USERS"].split(",")[0].strip(),
                                        "text": texto[:3500]}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{env['TELEGRAM_BOT_TOKEN']}/sendMessage",
                               data=dados, timeout=20).close()
        return True
    except Exception as e:   # a mensagem do erro poderia conter o token
        log(f"AVISO: não consegui avisar no Telegram ({type(e).__name__})")
        return False


def registrar(status, parado_s, tamanho, detalhe):
    with HISTORICO.open("a") as f:
        f.write("\t".join([dt.datetime.now().isoformat(timespec="seconds"), status, str(round(parado_s)),
                           str(tamanho), " ".join(detalhe.split())[:500]]) + "\n")


def resumo_semanal():
    agora = time.time()
    if RESUMO_ENVIADO.exists() and agora - RESUMO_ENVIADO.stat().st_mtime < DIAS_ENTRE_RESUMOS * 86400 - 3600:
        return
    desde = (dt.datetime.now() - dt.timedelta(days=DIAS_ENTRE_RESUMOS)).isoformat()
    linhas = [l.split("\t") for l in HISTORICO.read_text().splitlines()]
    linhas = [l for l in linhas if l[0] >= desde]
    certas = [l for l in linhas if l[1] == "ok"]
    texto = (f"Backup do stack de IA, resumo da semana\nCópias prontas: {len(certas)}\n"
             f"Falhas: {len(linhas) - len(certas)}\nÚltima: {gb(int(certas[-1][3]))}, "
             f"serviços parados por {int(certas[-1][2]) // 60} min {int(certas[-1][2]) % 60} s")
    if avisos:
        texto += "\nAvisos da última:\n- " + "\n- ".join(avisos[:8])
    if telegram(texto):
        RESUMO_ENVIADO.touch()


# ---------------------------------------------------------------- execução

def interromper(sinal, _quadro):
    raise Falha(f"interrompido (sinal {sinal})")


def copiar():
    """Faz a cópia completa. Devolve (segundos parado, bytes, serviços que não voltaram)."""
    conferir()
    esperar_livre()
    PARCIAL.mkdir()
    exportacoes = PARCIAL / "exportacoes"
    exportacoes.mkdir()

    a_religar = [[t, n] for t, n in SERVICOS if ligado(t, n)]
    inicio = time.monotonic()
    nao_voltaram = []
    try:
        RELIGAR.write_text(json.dumps(a_religar))   # gravado ANTES de parar qualquer coisa
        for tipo, nome in a_religar:
            parar(tipo, nome)
        exportar_postgres(exportacoes)
        exportar_qdrant(exportacoes)
        copiar_pastas()
        copiar_open_webui()
    finally:
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, signal.SIG_IGN)        # nada interrompe o religamento
        nao_voltaram = religar_tudo()
        parado = time.monotonic() - inicio
        if nao_voltaram:
            log(f"ERRO: não voltaram: {', '.join(nao_voltaram)}")
            avisos.append(f"serviços que NÃO voltaram: {', '.join(nao_voltaram)}")
        for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(s, interromper)
    log(f"Serviços religados; ficaram parados por {parado:.0f} s")

    # Daqui em diante o stack já está no ar
    copiar_sistema()
    gerar_manifestos()
    verificar_sqlite(PARCIAL)
    gravar_somas()
    tamanho = gravar_no_hd()
    return parado, tamanho, nao_voltaram


def principal():
    p = argparse.ArgumentParser(description="Pré-backup do stack de IA")
    p.add_argument("--simular", action="store_true", help="só confere; não para nem grava nada")
    p.add_argument("--verificar", metavar="CAMINHO", type=Path, help="confere uma cópia pronta ou restaurada")
    p.add_argument("--sem-telegram", action="store_true", help="não envia mensagens")
    args = p.parse_args()
    os.umask(0o077)
    os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")   # para o systemctl --user
    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, interromper)

    if args.simular or args.verificar:
        try:
            simular() if args.simular else verificar(args.verificar.resolve())
            return 0
        except Falha as e:
            log(f"FALHOU: {e}")
            return 1

    BASE.mkdir(parents=True, exist_ok=True)
    BASE.chmod(0o700)
    trava = (BASE / "trava").open("w")
    try:
        fcntl.flock(trava, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("Já existe um pré-backup rodando")
        return 75

    try:
        if PARCIAL.exists():          # sobra de uma execução interrompida
            shutil.rmtree(PARCIAL)
        if RELIGAR.exists():
            log("A execução anterior não terminou; religando o que ela parou")
            religar_tudo()
        TRAVA_BACKUPS.parent.mkdir(parents=True, exist_ok=True)
        fila = TRAVA_BACKUPS.open("a")
        log("Esperando a vez, se outro backup estiver rodando")
        fcntl.flock(fila, fcntl.LOCK_EX)
        parado, tamanho, nao_voltaram = copiar()
    except Exception as e:
        motivo = str(e) if isinstance(e, Falha) else f"{type(e).__name__}: {e}"
        log(f"FALHOU: {motivo}")
        registrar("ocupado" if isinstance(e, Ocupado) else "falha", 0, 0, motivo)
        if not args.sem_telegram:
            extra = [a for a in avisos if "NÃO voltaram" in a]
            telegram("Backup do stack de IA FALHOU\n" + "\n".join([motivo, *extra])
                     + "\nA última cópia boa foi mantida.")
        return 75 if isinstance(e, Ocupado) else 1
    finally:
        shutil.rmtree(PARCIAL, ignore_errors=True)   # tem senhas; não deixar no SSD

    registrar("ok", parado, tamanho, "; ".join(avisos))
    log(f"Pronto: {ARQUIVO} ({gb(tamanho)}), {len(avisos)} aviso(s)")
    if not args.sem_telegram:
        if nao_voltaram:
            telegram("Backup do stack de IA: cópia pronta, mas estes serviços NÃO voltaram: "
                     + ", ".join(nao_voltaram))
        resumo_semanal()
    return 0


if __name__ == "__main__":
    sys.exit(principal())
