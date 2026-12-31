# Restore do stack de IA (rascunho, etapa 16.1)

Situação em 31/12/2026: o backup roda no PC da IA e o **nível 1 passou** nas duas cópias, a do HD interno e a do externo, com a senha do restic digitada. **Os níveis 2 e 3 ainda não foram testados.** O que foi testado, e onde, está no fim.
Todos os comandos: **Terminal do Ubuntu**, sem venv.

## O que tem na cópia

Um arquivo só, com a última cópia: `/mnt/hd-dados/Backup_IA/ai-stack.tar` (HD interno). O `restic-arquivos` o leva para o HD externo quando o dock está ligado, com versões antigas e criptografia. **Nunca vai para a nuvem:** por isso fica fora das pastas sincronizadas.

O arquivo do HD interno tem senhas e não é criptografado. Dentro dele:

| Pasta | Conteúdo |
|---|---|
| `casa/` | `~/Projects/AI`, `~/.hermes`, `~/.paperclip`, as units do systemd e as pastas do Mem0 e do CrewAI, com a mesma estrutura da sua pasta pessoal |
| `exportacoes/` | Dump do Postgres do Mem0, um snapshot do Qdrant por collection e a chave secreta do Open WebUI |
| `open-webui/` | Dados do volume do Open WebUI (usuários, chats, uploads) |
| `sistema/` | Override do Ollama, `fstab`, configuração do GDM, fontes de programas do Ubuntu (apt) |
| `manifestos/` | Listas de modelos, imagens Docker, pacotes, programas de `~/.local/bin`, versões e commits |
| `SHA256SUMS` | Soma de cada arquivo, para provar que voltou igual |

**Chave secreta do Open WebUI** (`exportacoes/open-webui-secret-key`): entra na cópia por decisão de 30/12/2026. O Open WebUI a guarda dentro do container, não no volume, então ela precisa ser devolvida **antes** de ligar o container restaurado. Com ela, logins, conexões externas e configurações criptografadas continuam válidos. As conversas não dependem dela.

## Nível 1: conferir as cópias (cerca de 30 min)

**Prova que** a cópia voltou inteira e que a senha do restic funciona. Não mexe no stack.

1. A cópia do HD interno (não precisa do dock):

```
python3 ~/Projects/AI/backup/pre_backup.py --verificar /mnt/hd-dados/Backup_IA/ai-stack.tar
```

2. A cópia do HD externo. Com o dock ligado e depois de o `restic-arquivos` rodar. O restic vai **pedir a senha**: digite a que você guardou fora do PC. É assim que ela é testada.

```
mkdir -p ~/backups/restore-teste && \
restic -r /mnt/backup4tb/restic/arquivos restore latest --tag arquivos --include /mnt/hd-dados/Backup_IA --target ~/backups/restore-teste && \
python3 ~/Projects/AI/backup/pre_backup.py --verificar ~/backups/restore-teste/mnt/hd-dados/Backup_IA/ai-stack.tar
```

O `&& \` no fim das linhas é importante: faz tudo ser um comando só. Sem ele, a linha seguinte cairia no campo da senha.

Aprovado se as duas verificações terminarem em `Cópia íntegra`. **Este é o mínimo antes de atualizar o Hermes.**

A pasta `~/backups` fica fora do restic de arquivos, então o teste não entra no backup.

## Nível 2: containers paralelos (1 a 2 h)

**Prova que** os bancos abrem de verdade. Usa outros nomes e outras portas: o stack real continua no ar.

Primeiro, extrair a cópia:

```
mkdir -p ~/backups/restore-teste
tar -xf /mnt/hd-dados/Backup_IA/ai-stack.tar -C ~/backups/restore-teste
```

**Qdrant** (porta 16333):

```
cd ~/backups/restore-teste/ai-stack
docker run -d --name qdrant-teste -p 127.0.0.1:16333:6333 qdrant/qdrant:latest
sleep 5
for f in exportacoes/qdrant/*.snapshot; do
  c=$(basename "$f" .snapshot)
  curl -s -X POST "http://127.0.0.1:16333/collections/$c/snapshots/upload?priority=snapshot" -F "snapshot=@$f"; echo
  curl -s -X POST "http://127.0.0.1:16333/collections/$c/points/count" -H 'Content-Type: application/json' -d '{"exact":true}'; echo
done
cat exportacoes/qdrant/contagem.json
```

Aprovado se cada `count` for igual ao de `contagem.json`. O Qdrant só aceita um snapshot da mesma versão minor ou da anterior: não atualize a imagem entre o backup e o restore.

**Postgres do Mem0** (sem porta aberta):

```
cd ~/backups/restore-teste/ai-stack
docker run -d --name mem0-postgres-teste -e POSTGRES_HOST_AUTH_METHOD=trust pgvector/pgvector:pg17
sleep 10
docker exec -i mem0-postgres-teste psql -q -U postgres < exportacoes/mem0-postgres.sql 2>&1 | grep ERROR
docker exec mem0-postgres-teste psql -U postgres -d mem0_app -c '\dt'
```

Aprovado se o único erro for `role "postgres" already exists` (esperado) e a lista de tabelas aparecer.

**Open WebUI** (porta 18080):

```
cd ~/backups/restore-teste/ai-stack
docker create --name open-webui-teste -p 127.0.0.1:18080:8080 -v open-webui-teste:/app/backend/data ghcr.io/open-webui/open-webui:main
docker cp open-webui/. open-webui-teste:/app/backend/data
docker cp exportacoes/open-webui-secret-key open-webui-teste:/app/backend/.webui_secret_key
docker start open-webui-teste
```

No navegador, `http://localhost:18080`: aprovado se o login funcionar e os chats aparecerem. Os modelos não aparecem, porque este container não enxerga o Ollama. Ele também pode baixar os modelos auxiliares na primeira partida.

**Limpar** (apaga só os containers e o volume de teste):

```
docker rm -f qdrant-teste mem0-postgres-teste open-webui-teste
docker volume rm open-webui-teste
```

A pasta `~/backups/restore-teste` tem senhas em texto puro. Apague depois do nível 2.

## Nível 3: VM limpa (3 a 5 h, em outro dia)

**Prova que** dá para reinstalar o Ubuntu do zero. É também o roteiro do restore de verdade.

> **Só na VM: não ligar o gateway do Hermes.** Ele usaria o mesmo bot do Telegram ao mesmo tempo que o PC real, e as tarefas agendadas rodariam em dobro. As units restauradas já vêm habilitadas, por isso na VM elas não são copiadas (passo 3).
>
> A VM não tem a GPU, então ela não testa os modelos grandes.

1. Ubuntu 26.04 com o **mesmo nome de usuário**: várias configurações usam o caminho completo da pasta pessoal.
2. Fontes de programas: as antigas estão em `sistema/etc/apt/`, só para **consulta** (o que instalar está em `manifestos/apt-manual.txt`). As seções do README já recriam as do Docker e do Python 3.12.
   README, seções 0.4, 1 (só no PC real), 2 e 3: sistema, Ollama, Docker. Baixar os modelos de `manifestos/ollama-list.txt` e recriar as variantes (2.4).
3. Trazer o `ai-stack.tar` (do HD interno, ou do externo com o restic, como no nível 1), extrair em `~/backups/restore-teste` como no nível 2 e copiar para a pasta pessoal:

   No PC real:
   ```
   rsync -a ~/backups/restore-teste/ai-stack/casa/ ~/
   ```
   Na VM:
   ```
   rsync -a --exclude=/.config/systemd/user/ ~/backups/restore-teste/ai-stack/casa/ ~/
   ```
4. Override do Ollama: README 2.3. O `fstab` restaurado é só **consulta**: os discos têm outros identificadores após uma reinstalação, e copiar por cima pode impedir o boot.
5. **Qdrant:** criar o container (README 6.2) e enviar os snapshots, como no nível 2, trocando a porta 16333 por 6333.
6. **Mem0:** primeiro só o Postgres, depois o dump, e só então a API. Se a API subir antes, ela cria tabelas vazias que conflitam com o dump.
   ```
   cd ~/Projects/AI/ai-agents/mem0-server
   docker compose up -d postgres
   sleep 15
   docker exec -i mem0-postgres psql -q -U postgres < ~/backups/restore-teste/ai-stack/exportacoes/mem0-postgres.sql 2>&1 | grep ERROR
   docker compose build mem0
   docker compose up -d
   ```
   Dois erros são esperados: `role "postgres" already exists` e `database "mem0_app" already exists`.
7. **Open WebUI:** criar o container (README 4.1), parar, copiar os dados e ligar:
   ```
   docker stop open-webui
   docker cp ~/backups/restore-teste/ai-stack/open-webui/. open-webui:/app/backend/data
   docker cp ~/backups/restore-teste/ai-stack/exportacoes/open-webui-secret-key open-webui:/app/backend/.webui_secret_key
   docker start open-webui
   ```
8. **Crew:** recriar o venv (README 7.1 e 7.2). Versões exatas em `manifestos/pip-ai-agents_crewai_venv.txt`.
9. **Hermes:** instalador (README 5.3), sem refazer o wizard: a configuração já voltou. **Não verificado:** como o instalador reage a uma pasta `hermes-agent` que já existe. É um dos motivos do nível 3.
10. **Paperclip:** nvm e Node 24 (README 9.2), depois a instalação na versão de `manifestos/paperclip-version.txt` (README 9.3), **sem** `onboard`.
11. Só no PC real: ligar os serviços (README 8.4 e 9.4).
12. Checklist da seção 10 do README.

## Voltar atrás se a atualização do Hermes der errado

A cópia guarda os dados do Hermes e o código do `hermes-agent` (com o commit em `manifestos/git-commits.txt`), mas **não** os programas que ele baixa (`tools/` e `installs/`). Para uma volta rápida, sem depender de downloads, faça também o `.tar.gz` completo do `~/.hermes` (README 5.11) logo antes de atualizar.

## O que já foi testado (30 e 31/12/2026, fora do PC da IA)

Num ambiente isolado, com dados de mentira, Docker e systemd simulados:

- Cópia num arquivo só, relida do disco e verificada; um arquivo alterado de propósito foi recusado.
- Dump restaurado num Postgres novo (versão 16; a sua é a 17) e snapshots num Qdrant novo (1.19.1), com as contagens iguais.
- Falhas de propósito no meio da cópia: os serviços voltaram e a última cópia boa ficou intacta.

**Não testado:** abrir os dados restaurados no Qdrant, Postgres, Open WebUI, Hermes e Paperclip do PC da IA (níveis 2 e 3).
