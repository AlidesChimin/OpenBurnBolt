<p align="center">
  <img src="assets/logo.svg" alt="Logotipo OpenBurnBolt" width="128" height="128">
</p>

<h1 align="center">OpenBurnBolt: Gerenciamento e Gravação Remota de Discos Ópticos para Linux</h1>

<p align="center">
  <strong><em>Queime discos, não seu computador.</em></strong>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/Licen%C3%A7a-GPL--3.0--or--later-blue.svg" alt="Licença: GPL-3.0-or-later"></a>
  <a href="CHANGELOG.md"><img src="https://img.shields.io/badge/vers%C3%A3o-0.1.1-green.svg" alt="Versão 0.1.1"></a>
  <a href="https://doi.org/10.5281/zenodo.24737172"><img src="https://zenodo.org/badge/DOI/10.5281/zenodo.24737172.svg" alt="DOI"></a>
  <a href="#requisitos"><img src="https://img.shields.io/badge/plataforma-Ubuntu%2024.04%2B%20%7C%20Linux-orange.svg" alt="Plataforma: Ubuntu 24.04+ | Linux"></a>
</p>

> 🇺🇸 **Read in English:** [README.md](README.md) — *Burn discs, not your computer.*

O **OpenBurnBolt** é um software livre leve e seguro (`GPL-3.0-or-later`) em arquitetura cliente-servidor que permite **reaproveitar gravadores ópticos (CD/DVD) instalados em computadores ou servidores Linux, disponibilizando suas funcionalidades pela rede local (LAN)**.

Notebooks e desktops modernos raramente incluem leitor/gravador de CD/DVD, enquanto um servidor doméstico ou computador Linux antigo frequentemente mantém uma unidade óptica em perfeito funcionamento. O OpenBurnBolt evita infraestruturas pesadas (sem Docker, sem banco de dados externo e sem expor SSH aos clientes), encapsulando ferramentas consolidadas do Linux (**GNU `xorriso`**) em um serviço **HTTPS TLS 1.3** isolado e um cliente gráfico nativo **Ubuntu GTK4 / Libadwaita**.

---

## Funcionalidades

- **Acesso remoto ao gravador pela rede local:** Identifica o modelo da unidade, estado da bandeja, perfil da mídia (`CD-R`, `CD-RW`, `CD-ROM`, `DVD-R`, `DVD+R`, `DVD-RW`, `DVD+RW`, `DVD-ROM`), capacidade e rótulo do volume.
- **Leitura de discos de dados:** Lista arquivos e diretórios em discos ISO 9660 / Joliet / Rock Ridge, extrai arquivos selecionados preservando nomes UTF-8 e cria/baixa imagens `.iso` completas do disco.
- **Gravação de arquivos, pastas e imagens ISO:** Seleção por arrastar e soltar, medidor de capacidade, opção de verificação de integridade **SHA-256** pós-gravação e controles de apagamento/formatação para mídias regraváveis (`CD-RW`, `DVD-RW`, `DVD+RW`).
- **Ejeção remota da bandeja:** Ejeção controlada à distância quando o gravador estiver ocioso.
- **Segurança integrada:**
  - Transporte **TLS 1.3 estrito** (rejeita TLS 1.2) com **pinning SHA-256 do certificado antes do envio de credenciais**.
  - Tokens individuais por dispositivo armazenados como hash com sal no servidor e salvos no **Chaveiro do GNOME** no cliente.
  - **Perfis de acesso (`admin` / `operator`)** e tela gráfica de **Dispositivos Autorizados**: o administrador gera tokens identificados por apelido do computador, copia o token recém-gerado (exibição única) e a impressão digital TLS, e revoga acessos diretamente pela interface, sem precisar acessar o servidor por SSH.
  - **Proteção contra apagamento acidental:** Operações destrutivas em mídias com dados exigem confirmação explícita vinculada ao estado atual da bandeja/mídia (`tray_change_epoch` + `media_state_token`).
  - **Isolamento de armazenamento e do sistema:** Executa sob usuário dedicado `openburnbolt` sem privilégios de `root` (`systemd` endurecido), valida uploads com SHA-256 em streaming e monitora `statvfs` continuamente para respeitar a quota temporária do OpenBurnBolt e a reserva mínima de espaço livre do servidor.
  - **Recuperação segura após falhas:** Operações ópticas interrompidas por queda de energia ou reinicialização entram em estado `indeterminate` e nunca são reiniciadas automaticamente.
  - **Consumo ocioso desprezível:** ~30 MiB de RAM e ~0% de CPU quando ocioso.

---

## Capturas de tela

*Todas as capturas abaixo foram obtidas diretamente da interface real GTK4 / Libadwaita conectada ao gravador simulado interno com dados fictícios.*

| Tela de Gravação e Estado da Mídia (`Gravar`) | Leitura e Extração de Disco (`Ler Disco`) |
| :---: | :---: |
| ![Tela de Gravação do OpenBurnBolt](assets/screenshots/01-burn-view.png) | ![Tela de Leitura do OpenBurnBolt](assets/screenshots/02-read-view.png) |

| Gerenciamento de Dispositivos Autorizados (Administrador) |
| :---: |
| ![Dispositivos Autorizados do OpenBurnBolt](assets/screenshots/03-authorized-devices.png) |

---

## Arquitetura simplificada

```text
+---------------------------------------+         HTTPS (TLS 1.3 + Pin SHA-256)         +------------------------------------------+
| OpenBurnBolt Desktop (Cliente Ubuntu) | <-------------------------------------------> | OpenBurnBolt Server (Servidor Linux/LAN) |
|                                       |         Token individual por computador       |                                          |
|  - Python 3 + GTK4 / Libadwaita       |                                               |  - Python 3 + FastAPI + Uvicorn          |
|  - Chaveiro do GNOME (tokens)         |  Streaming de arquivos com conferência SHA256 |  - SQLite WAL (tokens, lock, estado)     |
|  - Gestão gráfica de dispositivos     |                                               |  - Guarda contínua statvfs (quota)       |
+---------------------------------------+                                               |  - Serviço systemd isolado: openburnbolt |
                                                                                        +--------------------+---------------------+
                                                                                                             | shell=False
                                                                                                             v
                                                                                        +------------------------------------------+
                                                                                        |  GNU xorriso -> /dev/sr0 (grupo cdrom)   |
                                                                                        +------------------------------------------+
```

- **Servidor (`openburnbolt-server`):** API HTTPS/JSON headless na porta `8743/tcp` (IP da LAN configurável). Controla o acesso exclusivo ao gravador (`HTTP 409 DRIVE_BUSY`) e remove arquivos temporários automaticamente.
- **Cliente (`openburnbolt-desktop`):** Aplicativo gráfico nativo Ubuntu em GTK4/Libadwaita em português brasileiro (com estrutura `gettext` pronta para traduções futuras).

---

## Transparência sobre testes e homologação física

O OpenBurnBolt diferencia de forma explícita o que foi verificado por testes automatizados, o que já foi validado em hardware óptico real e o que ainda aguarda homologação com mídias físicas graváveis:

| Funcionalidade | Testes Automatizados (`pytest` + `xorriso stdio:`) | Homologação com Gravador Físico | Observações |
|---|:---:|:---:|---|
| TLS 1.3 estrito, rejeição de TLS 1.2 e pinning pré-credencial | **Verificado** | **Verificado** | Testado localmente e em rede local |
| Autenticação por token, RBAC (`admin`/`operator`), gestão gráfica de dispositivos e proteção do último admin | **Verificado** | **Verificado** | Testado localmente e em rede local |
| Bloqueio de concorrência (3 clientes) e privacidade entre clientes | **Verificado** | — | Verificado na suíte automatizada L2 |
| Quota de armazenamento, corte por espaço livre mínimo e recuperação segura (`indeterminate`) | **Verificado** | — | Verificado na suíte automatizada L2 |
| Identificação do gravador físico e detecção de bandeja vazia | **Verificado** | **Verificado** | Validado em unidade óptica SATA real |
| **Leitura de DVD-ROM físico, listagem, extração de arquivos, criação de ISO, integridade SHA-256, transferência na LAN e ejeção remota** | **Verificado** | **Verificado** | **Validado pelo autor com DVD físico real** |
| **Gravação física em CD/DVD (arquivos e imagens ISO)** | **Verificado** *(imagem virtual `stdio:`)* | **Pendente de homologação física** | **Ainda não homologado com mídias físicas graváveis** |
| **Apagamento e formatação física (`CD-RW`, `DVD-RW`, `DVD+RW`)** | **Verificado** *(imagem virtual `stdio:`)* | **Pendente de homologação física** | **Ainda não homologado com mídias regraváveis físicas** |
| **Verificação SHA-256 pós-gravação em disco físico** | **Verificado** *(imagem virtual `stdio:`)* | **Pendente de homologação física** | **Ainda não homologado em discos gravados fisicamente** |

> **Importante:** Os fluxos de gravação, apagamento e regravação foram validados integralmente contra o alvo virtual `stdio:` do GNU `xorriso` e na suíte automatizada, mas **ainda não foram homologados em mídias físicas graváveis/regraváveis**. Relatos de testes em outros gravadores Linux são bem-vindos via *Issues* no GitHub.

---

## Requisitos

### Servidor (computador ou servidor Linux com gravador óptico)
- Ubuntu 24.04 LTS (ou distribuição Debian/Ubuntu compatível com Python >= 3.11)
- Gravador óptico acessível em `/dev/sr0` (ou caminho persistente `/dev/disk/by-id/...`)
- Dependências APT nativas (instaladas automaticamente pelo `.deb`):
  `python3 (>= 3.11)`, `python3-fastapi`, `python3-pydantic`, `uvicorn`, `python3-cryptography`, `xorriso` (recomendado: `python3-pyudev`)

### Cliente Desktop (computadores Ubuntu na rede local)
- Ubuntu 24.04 LTS (GNOME / GTK4 / Libadwaita)
- Dependências APT nativas (instaladas automaticamente pelo `.deb`):
  `python3 (>= 3.11)`, `python3-gi`, `gir1.2-gtk-4.0`, `gir1.2-adw-1`, `python3-httpx`, `python3-pydantic` (recomendado: `python3-secretstorage` para o Chaveiro do GNOME)

---

## Instalação

Baixe os instaladores `.deb` e o arquivo `SHA256SUMS` na página de [Releases do GitHub](https://github.com/AlidesChimin/OpenBurnBolt/releases) e confira a integridade antes de instalar:

```bash
sha256sum -c SHA256SUMS --ignore-missing
```

### 1. Instalar o Servidor (no computador Linux com o gravador óptico)

```bash
sudo apt update
sudo apt install ./openburnbolt-server_0.1.1_all.deb
```

### 2. Instalar o Cliente Desktop (em cada computador Ubuntu da rede)

```bash
sudo apt update
sudo apt install ./openburnbolt-desktop_0.1.1_all.deb
```

Após a instalação, abra o **OpenBurnBolt** pelo menu de aplicativos do Ubuntu ou execute `openburnbolt-desktop`.

---

## Configuração inicial do servidor

1. **Edite `/etc/openburnbolt/server.toml`** informando o IP local do servidor (`bind_host`) e o caminho do gravador (recomenda-se `/dev/disk/by-id/...`):

   ```bash
   sudo nano /etc/openburnbolt/server.toml
   ```

   Exemplo:
   ```toml
   [server]
   bind_host = "192.168.1.50"   # Substitua pelo IP da LAN do seu servidor
   port = 8743
   data_dir = "/var/lib/openburnbolt"

   [storage]
   quota_bytes = 17179869184             # Quota temporária do OpenBurnBolt (16 GiB)
   min_free_reserve_bytes = 16106127360  # Espaço livre mínimo reservado no servidor (15 GiB)

   [drive]
   backend = "xorriso"
   device = "/dev/sr0"                   # Ou /dev/disk/by-id/ata-...
   ```

2. **Gere o certificado autoassinado TLS 1.3** e anote a impressão digital SHA-256 exibida:

   ```bash
   sudo openburnbolt-ctl init-tls --config /etc/openburnbolt/server.toml
   ```

3. **Crie o primeiro token administrador** (configuração única inicial via terminal):

   ```bash
   sudo -u openburnbolt openburnbolt-ctl create-token --config /etc/openburnbolt/server.toml --name "Desktop Admin" --role admin
   ```

   Copie o token gerado (ele é exibido apenas uma vez).

4. **Habilite e inicie o serviço:**

   ```bash
   sudo systemctl enable --now openburnbolt-server.service
   sudo systemctl status openburnbolt-server.service
   ```

   *(Se houver firewall ativo, como `ufw`, libere a porta `8743/tcp` apenas para a sub-rede local.)*

---

## Autorização de novos computadores e gerenciamento de tokens (sem SSH)

Com o computador administrador conectado ao OpenBurnBolt Desktop:

1. Clique no botão **Dispositivos autorizados** (ícone de usuários) na barra superior (exibido apenas para perfis `admin`).
2. Informe um apelido para o computador (ex.: `Notebook da sala`), mantenha o perfil **Usuário padrão** (`operator`) e clique em **Gerar token**.
3. Clique em **Copiar token** (e, se desejar, em **Copiar SHA-256** para facilitar a conferência do certificado TLS).
4. No outro computador Ubuntu, abra o **OpenBurnBolt**:
   - Na primeira abertura, a janela **Conexão com o Servidor** abre automaticamente.
   - Informe o endereço do servidor (porta `8743`), clique em **Verificar TLS** para validar o certificado, cole o token e clique em **Salvar e Conectar**.
   - Nas utilizações seguintes, a conexão ocorre automaticamente usando o certificado salvo e o **Chaveiro do GNOME**.
5. Para revogar qualquer autorização, abra **Dispositivos autorizados** no computador administrador e clique em **Revogar**. A revogação tem efeito imediato (`HTTP 401`). O único administrador ativo é protegido contra revogação acidental (`HTTP 409 LAST_ADMIN_PROTECTED`).

---

## Modo demonstração e testes locais (sem gravador físico)

É possível testar toda a aplicação localmente com o gravador óptico simulado:

```bash
git clone https://github.com/AlidesChimin/OpenBurnBolt.git
cd OpenBurnBolt
python3 -m venv --system-site-packages .venv
.venv/bin/pip install fastapi uvicorn httpx pydantic cryptography secretstorage pytest pytest-asyncio
.venv/bin/pytest -v
bash scripts/run_local_demo.sh
```

Para gerar os pacotes `.deb` e o arquivo `SHA256SUMS` a partir do código-fonte:

```bash
bash packaging/build_debs.sh
```

---

## Atualização e desinstalação

### Atualização
Baixe a nova versão dos arquivos `.deb`, valide o `SHA256SUMS` e instale sobre os pacotes existentes (o arquivo `/etc/openburnbolt/server.toml`, os certificados TLS e os tokens são preservados):

```bash
# No servidor:
sudo apt install ./openburnbolt-server_<VERSAO>_all.deb
sudo systemctl restart openburnbolt-server.service

# Nos clientes desktop:
sudo apt install ./openburnbolt-desktop_<VERSAO>_all.deb
```

### Desinstalação

```bash
# Remover o servidor (use 'purge' para remover também /var/lib/openburnbolt e /etc/openburnbolt/tls):
sudo systemctl disable --now openburnbolt-server.service
sudo apt purge openburnbolt-server
sudo apt autoremove

# Remover o cliente desktop:
sudo apt purge openburnbolt-desktop
rm -rf ~/.config/openburnbolt
```

---

## Limitações conhecidas (v0.1.1)

- **Homologação física de gravação/apagamento pendente:** Apenas a leitura física de DVD-ROM, extração, criação de ISO e ejeção foram validadas em hardware real; gravação e apagamento em mídias físicas ainda estão validados apenas por testes automatizados (`xorriso stdio:`).
- **Sem suporte a UDF puro:** Discos formatados exclusivamente em UDF (sem ponte ISO 9660) são identificados e recusados com mensagem explicativa clara.
- **Apenas discos de dados:** CDs de áudio, autoria de DVD-Vídeo, Blu-ray (`BD-R`/`BD-RE`) e múltiplos gravadores simultâneos estão fora do escopo da versão 0.1.1.
- **Operação única por vez:** Apenas um cliente utiliza o gravador por vez (`HTTP 409 DRIVE_BUSY`).

---

## Citação e depósito científico

Para citar o **OpenBurnBolt** em trabalhos acadêmicos, técnicos ou institucionais (autor: **Alides Baptista Chimin Junior**, ORCID [0000-0002-7436-390X](https://orcid.org/0000-0002-7436-390X), Universidade Estadual do Centro-Oeste — UNICENTRO):

- **DOI geral do software (todas as versões):** [10.5281/zenodo.24737172](https://doi.org/10.5281/zenodo.24737172)
- **DOI da versão `0.1.1`:** [10.5281/zenodo.24737173](https://doi.org/10.5281/zenodo.24737173)

**Referência ABNT (NBR 6023):**
> CHIMIN JUNIOR, Alides Baptista. **OpenBurnBolt: Remote Optical Disc Burning and Management for Linux**. Versão 0.1.1. [S. l.]: Zenodo, 2026. Software. Disponível em: https://github.com/AlidesChimin/OpenBurnBolt. DOI: 10.5281/zenodo.24737173.

Consulte também [docs/CITATION.md](docs/CITATION.md) (ABNT, BibTeX e APA) e [`CITATION.cff`](CITATION.cff).

---

## Contribuições e licença

Contribuições são bem-vindas! Consulte [CONTRIBUTING.md](CONTRIBUTING.md) antes de enviar *pull requests* ou relatos de compatibilidade de hardware.

O OpenBurnBolt é Software Livre distribuído sob a licença **GNU General Public License v3.0 ou posterior (`GPL-3.0-or-later`)**. Consulte [LICENSE](LICENSE).
