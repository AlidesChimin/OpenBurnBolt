# SPDX-License-Identifier: GPL-3.0-or-later
"""OpenBurnBolt Desktop — Modern native Ubuntu GTK4 + Libadwaita GUI (pt_BR default, i18n-ready)."""

from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from openburnbolt_desktop.api_client import (
    APIError,
    ClientConfigStore,
    ClientSettings,
    OpenBurnBoltAPIClient,
)
from openburnbolt_shared.i18n import _
from openburnbolt_shared.schemas import (
    CreateTokenResponse,
    DiscTreeEntry,
    DriveState,
    DriveStatusResponse,
    EraseMode,
    MediaProfile,
    MediaStatus,
    OperationStatus,
    OperationType,
    OperationView,
    Role,
    SimulateMediaRequest,
    StartOperationRequest,
    StatusSummaryResponse,
    TokenSummary,
)
from openburnbolt_shared.tls_pinning import TLSPinMismatchError, format_fingerprint, normalize_fingerprint
from openburnbolt_shared.validation import collect_local_files_manifest, format_bytes, sha256_file

APP_ID = "io.github.openburnbolt.Desktop"
CSS_PATH = Path(__file__).resolve().parent / "style.css"
ICON_PATH = Path(__file__).resolve().parent / "icon.svg"


def _profile_label(profile: MediaProfile) -> str:
    if profile == MediaProfile.NONE:
        return _("Sem disco")
    if profile == MediaProfile.DVD_RW_SEQ:
        return "DVD-RW (Sequencial)"
    if profile == MediaProfile.DVD_RW_RO:
        return "DVD-RW (Sobrescrita)"
    return profile.value


def _erase_mode_label(mode: EraseMode) -> str:
    labels = {
        EraseMode.FAST: _("Apagamento rápido"),
        EraseMode.FULL: _("Apagamento completo"),
        EraseMode.RESTRICTED_OVERWRITE: _("Formatar para sobrescrita"),
        EraseMode.DEFORMAT: _("Reverter para modo sequencial"),
    }
    return labels.get(mode, mode.value)


def _format_iso_short(ts: Optional[str]) -> str:
    if not ts:
        return _("Nunca conectado")
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
        return dt.strftime("%d/%m/%Y %H:%M")
    except Exception:
        return ts[:16]


def _role_label(role: Role) -> str:
    return _("Administrador") if role == Role.ADMIN else _("Usuário padrão")


def _copy_to_clipboard(text: str) -> bool:
    display = Gdk.Display.get_default()
    if display is None:
        return False
    display.get_clipboard().set(text)
    return True


class ConnectionDialog(Adw.Window):
    """Clean preferences dialog for server address, TLS 1.3 TOFU pairing, and token."""

    def __init__(self, parent: "OpenBurnBoltWindow", settings: ClientSettings, on_saved) -> None:
        super().__init__(
            title=_("Conexão com o Servidor"),
            transient_for=parent,
            modal=True,
            default_width=500,
            default_height=490,
        )
        self._settings = settings
        self._on_saved = on_saved
        self._probed_pin: str = settings.pin_sha256
        self._probed_endpoint: Optional[Tuple[str, int]] = (
            (settings.host.strip(), int(settings.port)) if settings.pin_sha256 else None
        )

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        toolbar.add_top_bar(header)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        content.set_margin_top(16)
        content.set_margin_bottom(20)
        content.set_margin_start(20)
        content.set_margin_end(20)

        group_srv = Adw.PreferencesGroup(
            title=_("1. Servidor OpenBurnBolt"),
            description=_("Informe o endereço na rede local. Nas próximas aberturas a conexão será automática."),
        )
        self.host_row = Adw.EntryRow(title=_("Endereço (IP ou hostname)"))
        self.host_row.set_text(settings.host)
        group_srv.add(self.host_row)

        self.port_row = Adw.SpinRow.new_with_range(1, 65535, 1)
        self.port_row.set_title(_("Porta HTTPS"))
        self.port_row.set_value(settings.port)
        group_srv.add(self.port_row)
        content.append(group_srv)

        group_sec = Adw.PreferencesGroup(
            title=_("2. Certificado TLS e Token"),
            description=_("Valide o certificado do servidor e cole o token gerado pelo administrador (salvo no Chaveiro do GNOME)."),
        )
        self.pin_row = Adw.ActionRow(title=_("Impressão digital SHA-256 (TLS 1.3)"))
        self.pin_row.set_subtitle(
            format_fingerprint(settings.pin_sha256) if settings.pin_sha256 else _("Clique em \"Verificar TLS\" para validar")
        )
        self.pin_row.add_css_class("monospace-pin")

        probe_btn = Gtk.Button(label=_("Verificar TLS"))
        probe_btn.set_valign(Gtk.Align.CENTER)
        probe_btn.connect("clicked", self._on_probe_clicked)
        self.pin_row.add_suffix(probe_btn)
        group_sec.add(self.pin_row)

        self.token_row = Adw.PasswordEntryRow(title=_("Token de acesso do cliente"))
        self.token_row.set_text(settings.token)
        group_sec.add(self.token_row)
        content.append(group_sec)

        self.feedback_label = Gtk.Label(xalign=0.0, wrap=True)
        self.feedback_label.add_css_class("dim-label")
        content.append(self.feedback_label)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, halign=Gtk.Align.END)
        cancel_btn = Gtk.Button(label=_("Cancelar"))
        cancel_btn.connect("clicked", lambda *_: self.close())
        save_btn = Gtk.Button(label=_("Salvar e Conectar"))
        save_btn.add_css_class("suggested-action")
        save_btn.connect("clicked", self._on_save_clicked)
        actions.append(cancel_btn)
        actions.append(save_btn)
        content.append(actions)

        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        scrolled.set_child(content)
        toolbar.set_content(scrolled)
        self.set_content(toolbar)

    def _on_probe_clicked(self, _btn) -> None:
        host = self.host_row.get_text().strip()
        port = int(self.port_row.get_value())
        if not host:
            self.feedback_label.set_text(_("Informe o endereço do servidor antes de verificar o certificado."))
            return
        self.feedback_label.set_text(_("Consultando certificado TLS 1.3 do servidor..."))

        def worker():
            try:
                fp_fmt, tls_ver = OpenBurnBoltAPIClient.probe_certificate(host, port)
                GLib.idle_add(self._on_probe_ok, host, port, fp_fmt, tls_ver)
            except Exception as exc:
                GLib.idle_add(self.feedback_label.set_text, f"Erro TLS: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _on_probe_ok(self, host: str, port: int, fp_fmt: str, tls_ver: str) -> None:
        self._probed_pin = normalize_fingerprint(fp_fmt)
        self._probed_endpoint = (host, port)
        self.pin_row.set_subtitle(fp_fmt)
        self.feedback_label.set_text(
            _("Certificado validado em %s. Confira a impressão digital com o servidor, cole o token e clique em Salvar.")
            % tls_ver
        )

    def _on_save_clicked(self, _btn) -> None:
        host = self.host_row.get_text().strip()
        port = int(self.port_row.get_value())
        token = self.token_row.get_text().strip()
        if not host:
            self.feedback_label.set_text(_("Informe o endereço do servidor."))
            return
        if not self._probed_pin or self._probed_endpoint != (host, port):
            self.feedback_label.set_text(
                _("Clique em \"Verificar TLS\" para validar o certificado deste servidor antes de conectar.")
            )
            return
        if not token:
            self.feedback_label.set_text(_("Cole o token de acesso fornecido pelo administrador."))
            return

        new_settings = ClientSettings(
            host=host,
            port=port,
            token=token,
            pin_sha256=self._probed_pin,
        )
        self._on_saved(new_settings)
        self.close()


class AuthorizedDevicesDialog(Adw.Window):
    """Admin-only dialog to create, copy (one-time), list, and revoke client access tokens."""

    def __init__(
        self,
        parent: "OpenBurnBoltWindow",
        api: OpenBurnBoltAPIClient,
        settings: ClientSettings,
        current_client_id: Optional[str] = None,
    ) -> None:
        super().__init__(
            title=_("Dispositivos Autorizados"),
            transient_for=parent,
            modal=True,
            default_width=560,
            default_height=600,
        )
        self._api = api
        self._settings = settings
        self._current_client_id = current_client_id
        self._last_generated_token: str = ""

        self._toast_overlay = Adw.ToastOverlay()
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()

        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text=_("Atualizar lista"))
        refresh_btn.connect("clicked", lambda *_: self._load_tokens_async())
        header.pack_start(refresh_btn)
        toolbar.add_top_bar(header)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        content.set_margin_top(16)
        content.set_margin_bottom(20)
        content.set_margin_start(20)
        content.set_margin_end(20)

        # --- Group 1: Generate new device token ---
        create_group = Adw.PreferencesGroup(
            title=_("Autorizar novo computador"),
            description=_("Gere um token individual para identificar cada computador da rede sem usar SSH."),
        )
        self.name_row = Adw.EntryRow(title=_("Apelido do computador (ex.: Notebook da sala)"))
        self.name_row.connect("entry-activated", lambda *_: self._on_generate_clicked())
        create_group.add(self.name_row)

        self.role_row = Adw.ComboRow(title=_("Perfil de acesso"))
        self.role_row.set_model(
            Gtk.StringList.new(
                [
                    _("Usuário padrão (gravar, ler e ejetar)"),
                    _("Administrador (inclui gerenciar dispositivos)"),
                ]
            )
        )
        self.role_row.set_selected(0)
        create_group.add(self.role_row)

        gen_row = Adw.ActionRow(
            title=_("Gerar token de acesso"),
            subtitle=_("O token completo será exibido uma única vez após a criação."),
        )
        self.generate_btn = Gtk.Button(label=_("Gerar token"), valign=Gtk.Align.CENTER)
        self.generate_btn.add_css_class("suggested-action")
        self.generate_btn.connect("clicked", lambda *_: self._on_generate_clicked())
        gen_row.add_suffix(self.generate_btn)
        create_group.add(gen_row)
        content.append(create_group)

        # --- One-time token reveal card (hidden until created) ---
        self.reveal_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.reveal_card.add_css_class("token-reveal-card")
        self.reveal_card.set_visible(False)

        self.reveal_title_lbl = Gtk.Label(xalign=0.0, wrap=True)
        self.reveal_title_lbl.add_css_class("heading")
        self.reveal_card.append(self.reveal_title_lbl)

        warn_lbl = Gtk.Label(
            label=_("Copie agora: por segurança, o servidor armazena apenas o hash e não exibirá este token novamente."),
            xalign=0.0,
            wrap=True,
        )
        warn_lbl.add_css_class("dim-label")
        self.reveal_card.append(warn_lbl)

        token_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.reveal_token_lbl = Gtk.Label(xalign=0.0, selectable=True, wrap=True, hexpand=True)
        self.reveal_token_lbl.add_css_class("monospace-pin")
        token_line.append(self.reveal_token_lbl)

        copy_tok_btn = Gtk.Button(label=_("Copiar token"), valign=Gtk.Align.CENTER)
        copy_tok_btn.add_css_class("suggested-action")
        copy_tok_btn.connect("clicked", lambda *_: self._on_copy_token())
        token_line.append(copy_tok_btn)
        self.reveal_card.append(token_line)

        pin_fmt = format_fingerprint(settings.pin_sha256) if settings.pin_sha256 else "—"
        info_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        info_lbl = Gtk.Label(
            label=_("Servidor: %s:%d · SHA-256 TLS: %s") % (settings.host, settings.port, pin_fmt[:23] + "…"),
            xalign=0.0,
            wrap=True,
            hexpand=True,
        )
        info_lbl.add_css_class("caption")
        info_lbl.add_css_class("dim-label")
        info_line.append(info_lbl)

        if settings.pin_sha256:
            copy_pin_btn = Gtk.Button(label=_("Copiar SHA-256"), valign=Gtk.Align.CENTER)
            copy_pin_btn.add_css_class("flat")
            copy_pin_btn.connect("clicked", lambda *_: self._on_copy_pin(pin_fmt))
            info_line.append(copy_pin_btn)
        self.reveal_card.append(info_line)
        content.append(self.reveal_card)

        # --- Group 2: Registered devices list ---
        list_group = Adw.PreferencesGroup(
            title=_("Dispositivos cadastrados"),
            description=_("Revogue imediatamente qualquer computador que não deva mais acessar o gravador."),
        )
        self.devices_list = Gtk.ListBox()
        self.devices_list.set_selection_mode(Gtk.SelectionMode.NONE)
        self.devices_list.add_css_class("boxed-list")
        list_group.add(self.devices_list)
        content.append(list_group)

        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        scrolled.set_child(content)
        toolbar.set_content(scrolled)
        self._toast_overlay.set_child(toolbar)
        self.set_content(self._toast_overlay)

        self._load_tokens_async()

    def _toast(self, message: str) -> None:
        self._toast_overlay.add_toast(Adw.Toast(title=message, timeout=4))

    def _on_copy_token(self) -> None:
        if self._last_generated_token and _copy_to_clipboard(self._last_generated_token):
            self._toast(_("Token copiado para a área de transferência."))

    def _on_copy_pin(self, pin_fmt: str) -> None:
        if _copy_to_clipboard(pin_fmt):
            self._toast(_("Impressão digital TLS copiada."))

    def _on_generate_clicked(self) -> None:
        name = self.name_row.get_text().strip()
        if len(name) < 2:
            self._toast(_("Informe um apelido com pelo menos 2 caracteres (ex.: Notebook da sala)."))
            return
        role = Role.ADMIN if self.role_row.get_selected() == 1 else Role.OPERATOR
        self.generate_btn.set_sensitive(False)

        def worker():
            try:
                created = self._api.create_token(name, role=role)
                GLib.idle_add(self._on_token_created, created)
            except Exception as exc:
                GLib.idle_add(self._on_generate_error, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_generate_error(self, msg: str) -> None:
        self.generate_btn.set_sensitive(True)
        self._toast(msg)

    def _on_token_created(self, created: CreateTokenResponse) -> None:
        self.generate_btn.set_sensitive(True)
        self.name_row.set_text("")
        self.role_row.set_selected(0)
        self._last_generated_token = created.token
        self.reveal_title_lbl.set_text(
            _("Token gerado para \"%s\" (%s)") % (created.client_name, _role_label(created.role))
        )
        self.reveal_token_lbl.set_text(created.token)
        self.reveal_card.set_visible(True)
        self._toast(_("Novo token gerado. Copie-o agora."))
        self._load_tokens_async()

    def _load_tokens_async(self) -> None:
        def worker():
            try:
                tokens = self._api.list_tokens()
                GLib.idle_add(self._render_tokens, tokens)
            except Exception as exc:
                GLib.idle_add(self._toast, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _render_tokens(self, tokens: List[TokenSummary]) -> None:
        while True:
            child = self.devices_list.get_first_child()
            if child is None:
                break
            self.devices_list.remove(child)

        if not tokens:
            self.devices_list.append(Adw.ActionRow(title=_("Nenhum dispositivo cadastrado")))
            return

        active_admins = sum(1 for t in tokens if t.revoked_at is None and t.role == Role.ADMIN)

        for item in tokens:
            is_revoked = item.revoked_at is not None
            is_self = self._current_client_id is not None and item.client_id == self._current_client_id
            title = f"{item.client_name} {_('(Este computador)')}" if is_self else item.client_name
            status_txt = _("Revogado") if is_revoked else _("Ativo")
            last_seen = _format_iso_short(item.last_seen_at)
            subtitle = f"{_role_label(item.role)} · {status_txt} · {_('Último acesso:')} {last_seen}"

            row = Adw.ActionRow(title=title, subtitle=subtitle)
            icon_name = "security-high-symbolic" if item.role == Role.ADMIN else "computer-symbolic"
            row.add_prefix(Gtk.Image.new_from_icon_name(icon_name))

            if is_revoked:
                lbl = Gtk.Label(label=_("Revogado"), valign=Gtk.Align.CENTER)
                lbl.add_css_class("dim-label")
                row.add_suffix(lbl)
            else:
                rev_btn = Gtk.Button(label=_("Revogar"), valign=Gtk.Align.CENTER)
                rev_btn.add_css_class("destructive-action")
                if is_self and active_admins <= 1:
                    rev_btn.set_sensitive(False)
                    rev_btn.set_tooltip_text(_("Não é possível revogar o único administrador ativo."))
                else:
                    rev_btn.connect("clicked", lambda _b, target=item: self._confirm_revoke(target))
                row.add_suffix(rev_btn)

            self.devices_list.append(row)

    def _confirm_revoke(self, item: TokenSummary) -> None:
        dlg = Adw.MessageDialog(
            transient_for=self,
            heading=_("Revogar acesso de \"%s\"?") % item.client_name,
            body=_(
                "Este computador perderá imediatamente a permissão para acessar o servidor OpenBurnBolt. "
                "Se precisar reconectar no futuro, será necessário gerar um novo token."
            ),
        )
        dlg.add_response("cancel", _("Cancelar"))
        dlg.add_response("revoke", _("Revogar"))
        dlg.set_response_appearance("revoke", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")

        def _resp(_d, resp_id: str) -> None:
            if resp_id == "revoke":
                self._revoke_async(item.client_id)

        dlg.connect("response", _resp)
        dlg.present()

    def _revoke_async(self, client_id: str) -> None:
        def worker():
            try:
                self._api.revoke_token(client_id)
                GLib.idle_add(self._toast, _("Autorização revogada."))
                self._load_tokens_async()
            except Exception as exc:
                GLib.idle_add(self._toast, str(exc))

        threading.Thread(target=worker, daemon=True).start()


class OpenBurnBoltWindow(Adw.ApplicationWindow):
    """Main modern Ubuntu GTK4 + Libadwaita window for OpenBurnBolt Desktop."""

    def __init__(self, app: Adw.Application, config_dir: Optional[Path] = None) -> None:
        super().__init__(application=app, title="OpenBurnBolt", default_width=860, default_height=700)
        self.store = ClientConfigStore(config_dir=config_dir)
        self.settings = self.store.load()
        self.api = OpenBurnBoltAPIClient(self.settings)

        self._last_summary: Optional[StatusSummaryResponse] = None
        self._selected_paths: List[Path] = []
        self._selected_iso: Optional[Path] = None
        self._burn_mode: str = "files"  # "files" | "iso"
        self._disc_checks: Dict[str, Gtk.CheckButton] = {}
        self._local_uploading: bool = False
        self._pending_download_op_id: Optional[str] = None
        self._pending_download_dest: Optional[Path] = None
        self._sim_btn: Optional[Gtk.MenuButton] = None
        self._devices_btn: Optional[Gtk.Button] = None

        self._build_ui()
        self._refresh_async(initial=True)
        if not self.settings.pin_sha256 or not self.settings.token:
            GLib.idle_add(self._open_connection_dialog)
        GLib.timeout_add(1200, self._poll_tick)

    def _build_ui(self) -> None:
        self.toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()

        # --- HeaderBar ---
        header = Adw.HeaderBar()
        self.view_stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self.view_stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        # Left side: Refresh + Eject
        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text=_("Atualizar estado da mídia"))
        refresh_btn.connect("clicked", lambda *_: self._on_refresh_clicked())
        header.pack_start(refresh_btn)

        self.eject_btn = Gtk.Button(icon_name="media-eject-symbolic", tooltip_text=_("Ejetar bandeja"))
        self.eject_btn.connect("clicked", lambda *_: self._on_eject_clicked())
        header.pack_start(self.eject_btn)

        # Right side: Connection settings + Admin Devices (admin-only) + optional Simulator menu
        conn_btn = Gtk.Button(icon_name="network-server-symbolic", tooltip_text=_("Configurações de conexão"))
        conn_btn.connect("clicked", lambda *_: self._open_connection_dialog())
        header.pack_end(conn_btn)

        self._devices_btn = Gtk.Button(
            icon_name="system-users-symbolic",
            tooltip_text=_("Dispositivos autorizados"),
        )
        self._devices_btn.set_visible(False)
        self._devices_btn.connect("clicked", lambda *_: self._open_devices_dialog())
        header.pack_end(self._devices_btn)

        self._sim_btn = self._build_simulator_menu()
        self._sim_btn.set_visible(False)
        header.pack_end(self._sim_btn)

        toolbar_view.add_top_bar(header)

        # --- Main body ---
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        # Reinspection / warning banner
        self.alert_banner = Adw.Banner()
        self.alert_banner.set_button_label(_("Atualizar mídia"))
        self.alert_banner.connect("button-clicked", lambda *_: self._on_refresh_clicked())
        outer.append(self.alert_banner)

        clamp_top = Adw.Clamp(maximum_size=820)
        top_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        top_box.set_margin_top(14)
        top_box.set_margin_bottom(6)
        top_box.set_margin_start(18)
        top_box.set_margin_end(18)

        top_box.append(self._build_hero_card())
        self.progress_card = self._build_progress_card()
        self.progress_card.set_visible(False)
        top_box.append(self.progress_card)

        clamp_top.set_child(top_box)
        outer.append(clamp_top)

        # --- 2 clean views: Gravar | Ler Disco ---
        burn_page = self._build_burn_view()
        read_page = self._build_read_view()

        p1 = self.view_stack.add_titled(burn_page, "burn", _("Gravar"))
        p1.set_icon_name("media-optical-symbolic")
        p2 = self.view_stack.add_titled(read_page, "read", _("Ler Disco"))
        p2.set_icon_name("folder-open-symbolic")

        self.view_stack.set_vexpand(True)
        outer.append(self.view_stack)

        toolbar_view.set_content(outer)
        self.toast_overlay.set_child(toolbar_view)
        self.set_content(self.toast_overlay)

    def _build_simulator_menu(self) -> Gtk.MenuButton:
        menu = Gio.Menu()
        presets = [
            ("DVD-RW vazio (4,7 GB)", "sim.dvdrw_blank"),
            ("DVD-RW com dados (para testar alerta)", "sim.dvdrw_data"),
            ("DVD+RW vazio (4,7 GB)", "sim.dvdplusrw_blank"),
            ("DVD-R virgem (não regravável)", "sim.dvdr_blank"),
            ("CD-RW vazio (700 MB)", "sim.cdrw_blank"),
            ("Disco de dados com arquivos (para leitura)", "sim.data_disc"),
            ("Disco UDF puro (testar aviso)", "sim.pure_udf"),
            ("Bandeja vazia", "sim.empty"),
        ]
        for label, action_name in presets:
            menu.append(label, action_name)

        actions_map = {
            "dvdrw_blank": SimulateMediaRequest(
                action="insert", media_profile=MediaProfile.DVD_RW_SEQ, media_status=MediaStatus.BLANK
            ),
            "dvdrw_data": SimulateMediaRequest(
                action="insert",
                media_profile=MediaProfile.DVD_RW_SEQ,
                media_status=MediaStatus.CLOSED,
                volume_id="BACKUP_ANTIGO",
                has_data=True,
                sample_files={
                    "leiame.txt": "Conteúdo anterior do DVD-RW.\n",
                    "fotos/viagem.txt": "Registro fotográfico antigo.\n",
                },
            ),
            "dvdplusrw_blank": SimulateMediaRequest(
                action="insert", media_profile=MediaProfile.DVD_PLUS_RW, media_status=MediaStatus.BLANK
            ),
            "dvdr_blank": SimulateMediaRequest(
                action="insert", media_profile=MediaProfile.DVD_R, media_status=MediaStatus.BLANK
            ),
            "cdrw_blank": SimulateMediaRequest(
                action="insert", media_profile=MediaProfile.CD_RW, media_status=MediaStatus.BLANK
            ),
            "data_disc": SimulateMediaRequest(
                action="insert",
                media_profile=MediaProfile.DVD_R,
                media_status=MediaStatus.CLOSED,
                volume_id="DOCUMENTOS_2026",
                has_data=True,
                sample_files={
                    "README.txt": "Disco de dados OpenBurnBolt para teste de leitura e extração.\n",
                    "relatorios/resumo.txt": "Relatório doméstico de exemplo.\n",
                    "projetos/notas.md": "# Notas\nTeste de preservação UTF-8: ação, coração, edição.\n",
                },
            ),
            "pure_udf": SimulateMediaRequest(
                action="insert",
                media_profile=MediaProfile.DVD_R,
                media_status=MediaStatus.CLOSED,
                filesystem_type="pure_udf",
                volume_id="VIDEO_UDF",
                has_data=True,
            ),
            "empty": SimulateMediaRequest(action="eject"),
        }

        group = Gio.SimpleActionGroup()
        for key, payload in actions_map.items():
            act = Gio.SimpleAction.new(key, None)
            act.connect("activate", lambda _a, _p, req=payload: self._run_sim_media(req))
            group.add_action(act)
        self.insert_action_group("sim", group)

        btn = Gtk.MenuButton(
            label=_("Simular mídia"),
            menu_model=menu,
            tooltip_text=_("Trocar mídia virtual no servidor local simulado"),
        )
        return btn

    def _build_hero_card(self) -> Gtk.Box:
        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        card.add_css_class("hero-card")

        if ICON_PATH.exists():
            pic = Gtk.Picture.new_for_filename(str(ICON_PATH))
            pic.set_size_request(62, 62)
            pic.set_can_shrink(True)
            pic.set_tooltip_text(_("OpenBurnBolt — Queime discos, não seu computador."))
            card.append(pic)

        info_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)

        self.drive_title_lbl = Gtk.Label(label=_("Conectando ao servidor..."), xalign=0.0, hexpand=True)
        self.drive_title_lbl.add_css_class("title-3")
        top_row.append(self.drive_title_lbl)

        self.status_pill = Gtk.Label(label=_("Aguardando"))
        self.status_pill.add_css_class("status-pill")
        self.status_pill.add_css_class("pill-warn")
        top_row.append(self.status_pill)
        info_col.append(top_row)

        self.media_subtitle_lbl = Gtk.Label(
            label=_("Configure o endereço do servidor no botão superior direito se necessário."),
            xalign=0.0,
            wrap=True,
        )
        self.media_subtitle_lbl.add_css_class("dim-label")
        info_col.append(self.media_subtitle_lbl)

        self.server_storage_lbl = Gtk.Label(label="", xalign=0.0)
        self.server_storage_lbl.add_css_class("caption")
        self.server_storage_lbl.add_css_class("dim-label")
        info_col.append(self.server_storage_lbl)

        card.append(info_col)
        return card

    def _build_progress_card(self) -> Gtk.Box:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.add_css_class("progress-card")

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.progress_title_lbl = Gtk.Label(label=_("Operação em andamento"), xalign=0.0, hexpand=True)
        self.progress_title_lbl.add_css_class("heading")
        row.append(self.progress_title_lbl)

        self.cancel_op_btn = Gtk.Button(label=_("Cancelar"))
        self.cancel_op_btn.add_css_class("destructive-action")
        self.cancel_op_btn.connect("clicked", lambda *_: self._on_cancel_clicked())
        row.append(self.cancel_op_btn)
        card.append(row)

        self.progress_bar = Gtk.ProgressBar(show_text=True)
        card.append(self.progress_bar)

        self.progress_detail_lbl = Gtk.Label(label="", xalign=0.0, wrap=True)
        self.progress_detail_lbl.add_css_class("dim-label")
        card.append(self.progress_detail_lbl)
        return card

    def _build_burn_view(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        clamp = Adw.Clamp(maximum_size=820)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        box.set_margin_top(10)
        box.set_margin_bottom(24)
        box.set_margin_start(18)
        box.set_margin_end(18)

        # Mode switcher (Files/Folders vs ISO image)
        mode_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.CENTER)
        mode_row.add_css_class("linked")
        self.btn_mode_files = Gtk.ToggleButton(label=_("Arquivos e Pastas"), active=True)
        self.btn_mode_iso = Gtk.ToggleButton(label=_("Imagem ISO"), group=self.btn_mode_files)
        self.btn_mode_files.connect("toggled", self._on_mode_changed)
        mode_row.append(self.btn_mode_files)
        mode_row.append(self.btn_mode_iso)
        box.append(mode_row)

        # Drop zone + selection buttons
        drop_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        drop_box.add_css_class("drop-zone")
        drop_lbl = Gtk.Label(label=_("Arraste arquivos ou pastas para cá, ou selecione abaixo"))
        drop_lbl.add_css_class("heading")
        drop_box.append(drop_lbl)

        btn_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, halign=Gtk.Align.CENTER)
        self.btn_add_files = Gtk.Button(label=_("Adicionar arquivos"))
        self.btn_add_files.connect("clicked", lambda *_: self._pick_files())
        self.btn_add_folder = Gtk.Button(label=_("Adicionar pasta"))
        self.btn_add_folder.connect("clicked", lambda *_: self._pick_folder())
        self.btn_pick_iso = Gtk.Button(label=_("Escolher arquivo .iso"))
        self.btn_pick_iso.set_visible(False)
        self.btn_pick_iso.connect("clicked", lambda *_: self._pick_iso())
        self.btn_clear_sel = Gtk.Button(label=_("Limpar"))
        self.btn_clear_sel.connect("clicked", lambda *_: self._clear_selection())

        btn_bar.append(self.btn_add_files)
        btn_bar.append(self.btn_add_folder)
        btn_bar.append(self.btn_pick_iso)
        btn_bar.append(self.btn_clear_sel)
        drop_box.append(btn_bar)

        # Drag-and-drop support (Gdk.FileList)
        drop_target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop_target.connect("drop", self._on_files_dropped)
        drop_box.add_controller(drop_target)
        box.append(drop_box)

        # Selected items list + capacity bar
        self.selection_group = Adw.PreferencesGroup(title=_("Conteúdo selecionado"))
        self.selection_list_box = Gtk.ListBox()
        self.selection_list_box.add_css_class("boxed-list")
        self.selection_group.add(self.selection_list_box)
        box.append(self.selection_group)

        cap_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        cap_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.cap_used_lbl = Gtk.Label(label=_("Selecionado: 0 B"), xalign=0.0, hexpand=True)
        self.cap_used_lbl.add_css_class("caption")
        self.cap_total_lbl = Gtk.Label(label=_("Capacidade da mídia: —"), xalign=1.0)
        self.cap_total_lbl.add_css_class("caption")
        self.cap_total_lbl.add_css_class("dim-label")
        cap_header.append(self.cap_used_lbl)
        cap_header.append(self.cap_total_lbl)
        cap_box.append(cap_header)

        self.capacity_bar = Gtk.ProgressBar()
        self.capacity_bar.add_css_class("capacity-ok")
        cap_box.append(self.capacity_bar)
        box.append(cap_box)

        # Options group
        opts = Adw.PreferencesGroup(title=_("Opções da gravação"))
        self.vol_label_row = Adw.EntryRow(title=_("Nome do disco (rótulo)"))
        self.vol_label_row.set_text("OPENBURNBOLT_DADOS")
        opts.add(self.vol_label_row)

        self.verify_switch = Adw.SwitchRow(
            title=_("Verificar integridade após gravar"),
            subtitle=_("Relê o disco gravado e confere cada arquivo por SHA-256"),
        )
        self.verify_switch.set_active(True)
        opts.add(self.verify_switch)
        box.append(opts)

        # Primary Burn button
        action_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12, halign=Gtk.Align.END)
        self.burn_btn = Gtk.Button(label=_("Gravar Disco"))
        self.burn_btn.add_css_class("suggested-action")
        self.burn_btn.add_css_class("pill")
        self.burn_btn.connect("clicked", lambda *_: self._on_burn_clicked())
        action_bar.append(self.burn_btn)
        box.append(action_bar)

        # Contextual RW erase/format card (hidden for non-RW media!)
        self.rw_group = Adw.PreferencesGroup(
            title=_("Mídia regravável detectada"),
            description=_("Opções disponíveis de acordo com o perfil real da mídia inserida."),
        )
        rw_row = Adw.ActionRow(title=_("Apagar ou formatar disco regravável"))
        self.erase_combo = Gtk.DropDown()
        self.erase_combo.set_valign(Gtk.Align.CENTER)
        rw_row.add_suffix(self.erase_combo)

        self.erase_btn = Gtk.Button(label=_("Executar"))
        self.erase_btn.add_css_class("destructive-action")
        self.erase_btn.set_valign(Gtk.Align.CENTER)
        self.erase_btn.connect("clicked", lambda *_: self._on_erase_clicked())
        rw_row.add_suffix(self.erase_btn)
        self.rw_group.add(rw_row)
        self.rw_group.set_visible(False)
        box.append(self.rw_group)

        # Last operation result summary (distinguishes verified vs unverified!)
        self.last_result_group = Adw.PreferencesGroup(title=_("Última operação"))
        self.last_result_row = Adw.ActionRow(title=_("Nenhuma operação recente"))
        self.last_result_group.add(self.last_result_row)
        self.last_result_group.set_visible(False)
        box.append(self.last_result_group)

        self._refresh_selection_ui()
        clamp.set_child(box)
        scrolled.set_child(clamp)
        return scrolled

    def _build_read_view(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        clamp = Adw.Clamp(maximum_size=820)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        box.set_margin_top(12)
        box.set_margin_bottom(24)
        box.set_margin_start(18)
        box.set_margin_end(18)

        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.read_header_lbl = Gtk.Label(label=_("Conteúdo do disco inserido"), xalign=0.0, hexpand=True)
        self.read_header_lbl.add_css_class("heading")
        bar.append(self.read_header_lbl)

        load_tree_btn = Gtk.Button(label=_("Ler arquivos do disco"))
        load_tree_btn.connect("clicked", lambda *_: self._load_disc_tree())
        bar.append(load_tree_btn)

        self.copy_selected_btn = Gtk.Button(label=_("Copiar selecionados..."))
        self.copy_selected_btn.add_css_class("suggested-action")
        self.copy_selected_btn.set_sensitive(False)
        self.copy_selected_btn.connect("clicked", lambda *_: self._on_copy_selected_clicked())
        bar.append(self.copy_selected_btn)

        self.create_iso_btn = Gtk.Button(label=_("Criar imagem ISO..."))
        self.create_iso_btn.set_sensitive(False)
        self.create_iso_btn.connect("clicked", lambda *_: self._on_create_iso_clicked())
        bar.append(self.create_iso_btn)
        box.append(bar)

        self.read_status_page = Adw.StatusPage(
            icon_name="media-optical-symbolic",
            title=_("Nenhum conteúdo carregado"),
            description=_("Insira um disco de dados e clique em \"Ler arquivos do disco\"."),
        )
        box.append(self.read_status_page)

        self.disc_files_list = Gtk.ListBox()
        self.disc_files_list.add_css_class("boxed-list")
        self.disc_files_list.set_visible(False)
        box.append(self.disc_files_list)

        clamp.set_child(box)
        scrolled.set_child(clamp)
        return scrolled

    # --- UI helpers ---

    def _toast(self, message: str) -> None:
        self.toast_overlay.add_toast(Adw.Toast(title=message, timeout=4))

    def _open_connection_dialog(self) -> None:
        def on_saved(new_settings: ClientSettings) -> None:
            self.settings = new_settings
            self.store.save(new_settings)
            self.api.reconfigure(new_settings)
            self._toast(_("Configurações salvas. Conectando..."))
            self._refresh_async(initial=True)

        dlg = ConnectionDialog(self, self.settings, on_saved)
        dlg.present()

    def _open_devices_dialog(self) -> None:
        current_id = self._last_summary.client_id if self._last_summary else None
        dlg = AuthorizedDevicesDialog(self, self.api, self.settings, current_client_id=current_id)
        dlg.present()

    def _on_mode_changed(self, _btn) -> None:
        self._burn_mode = "files" if self.btn_mode_files.get_active() else "iso"
        is_files = self._burn_mode == "files"
        self.btn_add_files.set_visible(is_files)
        self.btn_add_folder.set_visible(is_files)
        self.btn_pick_iso.set_visible(not is_files)
        self.vol_label_row.set_visible(is_files)
        self._refresh_selection_ui()

    def _on_files_dropped(self, _target, value, _x, _y) -> bool:
        files = value.get_files() if hasattr(value, "get_files") else []
        added = 0
        for gfile in files:
            p = gfile.get_path()
            if not p:
                continue
            path = Path(p)
            if self._burn_mode == "iso":
                if path.is_file():
                    self._selected_iso = path
                    added += 1
                    break
            else:
                if path not in self._selected_paths:
                    self._selected_paths.append(path)
                    added += 1
        if added:
            self._refresh_selection_ui()
        return added > 0

    def _pick_files(self) -> None:
        dlg = Gtk.FileDialog(title=_("Selecionar arquivos"))
        dlg.open_multiple(self, None, self._on_files_picked)

    def _on_files_picked(self, dlg, result) -> None:
        try:
            gfiles = dlg.open_multiple_finish(result)
        except Exception:
            return
        for i in range(gfiles.get_n_items()):
            gf = gfiles.get_item(i)
            p = gf.get_path()
            if p:
                path = Path(p)
                if path not in self._selected_paths:
                    self._selected_paths.append(path)
        self._refresh_selection_ui()

    def _pick_folder(self) -> None:
        dlg = Gtk.FileDialog(title=_("Selecionar pasta"))
        dlg.select_folder(self, None, self._on_folder_picked)

    def _on_folder_picked(self, dlg, result) -> None:
        try:
            gf = dlg.select_folder_finish(result)
        except Exception:
            return
        p = gf.get_path()
        if p:
            path = Path(p)
            if path not in self._selected_paths:
                self._selected_paths.append(path)
            self._refresh_selection_ui()

    def _pick_iso(self) -> None:
        dlg = Gtk.FileDialog(title=_("Selecionar imagem ISO"))
        flt = Gtk.FileFilter()
        flt.set_name(_("Imagens ISO (*.iso)"))
        flt.add_pattern("*.iso")
        flt.add_pattern("*.ISO")
        store = Gio.ListStore.new(Gtk.FileFilter)
        store.append(flt)
        dlg.set_filters(store)
        dlg.open(self, None, self._on_iso_picked)

    def _on_iso_picked(self, dlg, result) -> None:
        try:
            gf = dlg.open_finish(result)
        except Exception:
            return
        p = gf.get_path()
        if p:
            self._selected_iso = Path(p)
            self._refresh_selection_ui()

    def _clear_selection(self) -> None:
        if self._burn_mode == "iso":
            self._selected_iso = None
        else:
            self._selected_paths.clear()
        self._refresh_selection_ui()

    def _estimate_selection_bytes(self) -> int:
        if self._burn_mode == "iso":
            if self._selected_iso and self._selected_iso.exists():
                return self._selected_iso.stat().st_size
            return 0
        total = 0
        for p in self._selected_paths:
            if p.is_file():
                total += p.stat().st_size
            elif p.is_dir():
                for sub in p.rglob("*"):
                    if sub.is_file() and not sub.is_symlink():
                        try:
                            total += sub.stat().st_size
                        except OSError:
                            pass
        return total

    def _refresh_selection_ui(self) -> None:
        while True:
            child = self.selection_list_box.get_first_child()
            if child is None:
                break
            self.selection_list_box.remove(child)

        if self._burn_mode == "iso":
            if self._selected_iso:
                row = Adw.ActionRow(
                    title=self._selected_iso.name,
                    subtitle=format_bytes(self._selected_iso.stat().st_size) if self._selected_iso.exists() else "",
                )
                row.add_prefix(Gtk.Image.new_from_icon_name("media-optical-symbolic"))
                self.selection_list_box.append(row)
            else:
                self.selection_list_box.append(Adw.ActionRow(title=_("Nenhuma imagem ISO selecionada")))
        else:
            if not self._selected_paths:
                self.selection_list_box.append(Adw.ActionRow(title=_("Nenhum arquivo ou pasta selecionado")))
            else:
                for p in self._selected_paths:
                    icon = "folder-symbolic" if p.is_dir() else "text-x-generic-symbolic"
                    sub = _("Pasta") if p.is_dir() else (format_bytes(p.stat().st_size) if p.exists() else "")
                    row = Adw.ActionRow(title=p.name, subtitle=sub)
                    row.add_prefix(Gtk.Image.new_from_icon_name(icon))
                    rm = Gtk.Button(icon_name="edit-delete-symbolic", valign=Gtk.Align.CENTER)
                    rm.add_css_class("flat")
                    rm.connect("clicked", lambda _b, target=p: self._remove_selected_path(target))
                    row.add_suffix(rm)
                    self.selection_list_box.append(row)

        est = self._estimate_selection_bytes()
        self.cap_used_lbl.set_text(_("Selecionado: %s") % format_bytes(est))
        cap = self._last_summary.drive.capacity_bytes if (self._last_summary and self._last_summary.drive.media_present) else 0
        self.capacity_bar.remove_css_class("capacity-ok")
        self.capacity_bar.remove_css_class("capacity-warn")
        self.capacity_bar.remove_css_class("capacity-over")
        if cap > 0:
            self.cap_total_lbl.set_text(_("Capacidade da mídia: %s") % format_bytes(cap))
            frac = min(1.0, est / cap)
            self.capacity_bar.set_fraction(frac)
            if est > cap:
                self.capacity_bar.add_css_class("capacity-over")
            elif frac > 0.85:
                self.capacity_bar.add_css_class("capacity-warn")
            else:
                self.capacity_bar.add_css_class("capacity-ok")
        else:
            self.cap_total_lbl.set_text(_("Capacidade da mídia: —"))
            self.capacity_bar.set_fraction(0.0)
            self.capacity_bar.add_css_class("capacity-ok")

    def _remove_selected_path(self, target: Path) -> None:
        self._selected_paths = [p for p in self._selected_paths if p != target]
        self._refresh_selection_ui()

    # --- Server polling & state application ---

    def _poll_tick(self) -> bool:
        if not self._local_uploading:
            self._refresh_async(initial=False)
        return True

    def _refresh_async(self, initial: bool = False) -> None:
        if not self.settings.pin_sha256 or not self.settings.token:
            self._apply_disconnected(_("Configure o servidor, o certificado TLS 1.3 e o token."))
            return

        def worker():
            try:
                summary = self.api.get_status()
                GLib.idle_add(self._apply_summary, summary)
            except TLSPinMismatchError as exc:
                GLib.idle_add(self._apply_disconnected, f"ALERTA TLS: {exc}")
            except APIError as exc:
                if exc.status_code == 401:
                    GLib.idle_add(
                        self._apply_disconnected,
                        _("Token inválido ou revogado. Abra as configurações de conexão para inserir um novo token."),
                    )
                elif initial:
                    GLib.idle_add(self._apply_disconnected, str(exc))
            except Exception as exc:
                if initial:
                    GLib.idle_add(self._apply_disconnected, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_disconnected(self, msg: str) -> None:
        self.drive_title_lbl.set_text(_("Servidor desconectado"))
        self.media_subtitle_lbl.set_text(msg)
        self.server_storage_lbl.set_text("")
        self._set_pill(_("Desconectado"), "pill-err")
        self.burn_btn.set_sensitive(False)
        self.eject_btn.set_sensitive(False)
        if self._devices_btn is not None:
            self._devices_btn.set_visible(False)

    def _set_pill(self, text: str, css_cls: str) -> None:
        self.status_pill.set_text(text)
        for c in ("pill-ok", "pill-busy", "pill-warn", "pill-err"):
            self.status_pill.remove_css_class(c)
        self.status_pill.add_css_class(css_cls)

    def _apply_summary(self, summary: StatusSummaryResponse) -> None:
        self._last_summary = summary
        drv = summary.drive
        sto = summary.storage

        if self._sim_btn is not None:
            self._sim_btn.set_visible(drv.backend_kind == "simulated")
        if self._devices_btn is not None:
            self._devices_btn.set_visible(summary.client_role == Role.ADMIN)

        self.drive_title_lbl.set_text(drv.drive_model)
        if drv.state == DriveState.BUSY:
            self._set_pill(_("Ocupado"), "pill-busy")
        elif drv.state == DriveState.NEEDS_REINSPECTION:
            self._set_pill(_("Conferir disco"), "pill-warn")
        else:
            self._set_pill(_("Pronto"), "pill-ok")

        if drv.state == DriveState.NEEDS_REINSPECTION:
            self.alert_banner.set_title(
                drv.needs_reinspection_reason
                or _("Operação anterior interrompida. Confira o disco na bandeja e atualize.")
            )
            self.alert_banner.set_revealed(True)
        else:
            self.alert_banner.set_revealed(False)

        if not drv.media_present:
            self.media_subtitle_lbl.set_text(
                _("Bandeja aberta — insira um CD ou DVD no servidor.")
                if drv.tray_open
                else _("Nenhuma mídia inserida no gravador.")
            )
        else:
            estado = _("com dados (%s)") % (drv.volume_id or format_bytes(drv.used_bytes)) if drv.has_data else _("vazio e pronto para gravar")
            rw_txt = (
                _("Somente leitura")
                if drv.media_profile in (MediaProfile.CD_ROM, MediaProfile.DVD_ROM)
                else (_("Regravável") if drv.is_rewritable else _("Gravação única"))
            )
            self.media_subtitle_lbl.set_text(
                f"{_profile_label(drv.media_profile)} · {rw_txt} · {estado} · Capacidade: {format_bytes(drv.capacity_bytes)}"
            )

        self.server_storage_lbl.set_text(
            _("Espaço livre no servidor: %s (quota OpenBurnBolt: %s / %s)")
            % (format_bytes(sto.fs_free_bytes), format_bytes(sto.staging_used_bytes), format_bytes(sto.staging_quota_bytes))
        )

        # Update RW erase controls ONLY when RW media is present
        if drv.media_present and drv.is_rewritable and drv.supported_erase_modes:
            self._rw_modes = drv.supported_erase_modes
            model = Gtk.StringList.new([_erase_mode_label(m) for m in self._rw_modes])
            self.erase_combo.set_model(model)
            self.rw_group.set_visible(True)
            self.erase_btn.set_sensitive(drv.state == DriveState.IDLE and not self._local_uploading)
        else:
            self._rw_modes = []
            self.rw_group.set_visible(False)

        idle = drv.state == DriveState.IDLE and not self._local_uploading
        self.eject_btn.set_sensitive(idle)
        self.burn_btn.set_sensitive(idle and drv.media_present)
        self.create_iso_btn.set_sensitive(idle and drv.media_present and drv.has_data)

        # Active operation card
        op = summary.active_operation
        if op is not None and not self._local_uploading:
            self.progress_card.set_visible(True)
            who = _("Sua operação") if op.is_mine else _("Outro cliente usando o gravador")
            self.progress_title_lbl.set_text(f"{who} — {op.status.value}")
            self.progress_bar.set_fraction(max(0.0, min(1.0, op.progress_pct / 100.0)))
            self.progress_bar.set_text(f"{int(op.progress_pct)}%")
            self.progress_detail_lbl.set_text(op.phase_message)
            self.cancel_op_btn.set_visible(op.is_mine)
        elif not self._local_uploading:
            self.progress_card.set_visible(False)

        # Last finished operation summary + automatic download trigger for extract/create_iso
        last = summary.last_operation
        if last is not None:
            self.last_result_group.set_visible(True)
            if last.status == OperationStatus.VERIFIED:
                self.last_result_row.set_title(_("Gravação verificada (SHA-256)"))
                self.last_result_row.set_subtitle(last.phase_message)
            elif last.status == OperationStatus.COMPLETED:
                lbl = _("Gravação finalizada (não verificada)") if last.operation_type in (OperationType.BURN_FILES, OperationType.BURN_ISO) else _("Operação concluída")
                self.last_result_row.set_title(lbl)
                self.last_result_row.set_subtitle(last.phase_message)
            elif last.status == OperationStatus.INDETERMINATE:
                self.last_result_row.set_title(_("Resultado indeterminado — confira o disco"))
                self.last_result_row.set_subtitle(last.error_detail or last.phase_message)
            elif last.status == OperationStatus.FAILED:
                self.last_result_row.set_title(_("Operação falhou"))
                self.last_result_row.set_subtitle(last.error_detail or last.phase_message)
            else:
                self.last_result_row.set_title(_("Operação cancelada"))
                self.last_result_row.set_subtitle(last.phase_message)

            if (
                self._pending_download_op_id == last.operation_id
                and last.artifact_ready
                and self._pending_download_dest is not None
            ):
                op_id = self._pending_download_op_id
                dest = self._pending_download_dest
                self._pending_download_op_id = None
                self._pending_download_dest = None
                self._download_artifact_async(op_id, dest)

        self._refresh_selection_ui()

    # --- Actions ---

    def _on_refresh_clicked(self) -> None:
        def worker():
            try:
                self.api.refresh_drive()
                summary = self.api.get_status()
                GLib.idle_add(self._apply_summary, summary)
                GLib.idle_add(self._toast, _("Estado da mídia atualizado."))
            except Exception as exc:
                GLib.idle_add(self._toast, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_eject_clicked(self) -> None:
        def worker():
            try:
                self.api.eject_drive()
                summary = self.api.get_status()
                GLib.idle_add(self._apply_summary, summary)
                GLib.idle_add(self._toast, _("Bandeja ejetada."))
            except Exception as exc:
                GLib.idle_add(self._toast, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _run_sim_media(self, req: SimulateMediaRequest) -> None:
        def worker():
            try:
                self.api.simulate_media(req)
                summary = self.api.get_status()
                GLib.idle_add(self._apply_summary, summary)
                GLib.idle_add(self._toast, _("Mídia simulada atualizada."))
            except Exception as exc:
                GLib.idle_add(self._toast, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _confirm_destructive(self, title: str, body: str, confirm_label: str, on_confirm) -> None:
        dlg = Adw.MessageDialog(transient_for=self, heading=title, body=body)
        dlg.add_response("cancel", _("Cancelar"))
        dlg.add_response("confirm", confirm_label)
        dlg.set_response_appearance("confirm", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")

        def _resp(_d, resp_id: str) -> None:
            if resp_id == "confirm":
                on_confirm()

        dlg.connect("response", _resp)
        dlg.present()

    def _on_burn_clicked(self) -> None:
        if not self._last_summary:
            return
        drv = self._last_summary.drive
        if self._burn_mode == "iso" and not self._selected_iso:
            self._toast(_("Escolha uma imagem ISO primeiro."))
            return
        if self._burn_mode == "files" and not self._selected_paths:
            self._toast(_("Adicione ao menos um arquivo ou pasta."))
            return
        est = self._estimate_selection_bytes()
        if drv.capacity_bytes > 0 and est > drv.capacity_bytes:
            self._toast(_("Os arquivos selecionados excedem a capacidade da mídia inserida."))
            return

        if drv.has_data:
            if not drv.is_rewritable:
                self._toast(_("O disco inserido já contém dados e não é regravável."))
                return
            self._confirm_destructive(
                _("Sobrescrever mídia regravável com dados?"),
                _(
                    "O disco atual (%s — %s) já contém dados que serão perdidos permanentemente. Deseja continuar?"
                )
                % (_profile_label(drv.media_profile), drv.volume_id or format_bytes(drv.used_bytes)),
                _("Sobrescrever e Gravar"),
                lambda: self._start_burn_flow(confirm_data_loss=True),
            )
            return

        self._start_burn_flow(confirm_data_loss=False)

    def _start_burn_flow(self, confirm_data_loss: bool) -> None:
        assert self._last_summary is not None
        drv = self._last_summary.drive
        mode = self._burn_mode
        label = self.vol_label_row.get_text().strip() or "OPENBURNBOLT"
        verify = self.verify_switch.get_active()
        paths = list(self._selected_paths)
        iso_path = self._selected_iso

        self._local_uploading = True
        self.progress_card.set_visible(True)
        self.cancel_op_btn.set_visible(False)
        self.progress_title_lbl.set_text(_("Preparando e enviando arquivos ao servidor..."))
        self.progress_bar.set_fraction(0.0)
        self.progress_bar.set_text("0%")
        self.burn_btn.set_sensitive(False)

        def worker():
            try:
                if mode == "iso":
                    assert iso_path is not None
                    GLib.idle_add(self.progress_detail_lbl.set_text, _("Calculando SHA-256 da imagem ISO..."))
                    iso_hash = sha256_file(iso_path)
                    items = [(iso_path, iso_path.name, iso_path.stat().st_size, iso_hash)]
                    op_type = OperationType.BURN_ISO
                else:
                    GLib.idle_add(self.progress_detail_lbl.set_text, _("Calculando manifesto SHA-256 dos arquivos..."))
                    items, _total = collect_local_files_manifest(paths)
                    op_type = OperationType.BURN_FILES

                def up_prog(pct: float, msg: str) -> None:
                    GLib.idle_add(self.progress_bar.set_fraction, max(0.0, min(1.0, pct / 100.0)))
                    GLib.idle_add(self.progress_bar.set_text, f"{int(pct)}%")
                    GLib.idle_add(self.progress_detail_lbl.set_text, msg)

                staging = self.api.upload_files_for_burn(mode, label, items, progress_cb=up_prog)
                req = StartOperationRequest(
                    operation_type=op_type,
                    staging_id=staging.staging_id,
                    volume_label=label,
                    verify_after_burn=verify,
                    expected_tray_change_epoch=drv.tray_change_epoch,
                    expected_media_state_token=drv.media_state_token,
                    confirm_data_loss=confirm_data_loss,
                )
                self.api.start_operation(req)
                GLib.idle_add(self._on_upload_handed_off)
            except Exception as exc:
                GLib.idle_add(self._on_upload_failed, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_upload_handed_off(self) -> None:
        self._local_uploading = False
        self._toast(_("Gravação iniciada no servidor."))
        self._refresh_async(initial=False)

    def _on_upload_failed(self, err: str) -> None:
        self._local_uploading = False
        self.progress_card.set_visible(False)
        self._toast(err)
        self._refresh_async(initial=False)

    def _on_erase_clicked(self) -> None:
        if not self._last_summary or not self._rw_modes:
            return
        drv = self._last_summary.drive
        idx = self.erase_combo.get_selected()
        mode = self._rw_modes[idx] if 0 <= idx < len(self._rw_modes) else self._rw_modes[0]
        op_type = OperationType.FORMAT_RW if mode == EraseMode.RESTRICTED_OVERWRITE else OperationType.ERASE_RW

        def execute():
            def worker():
                try:
                    req = StartOperationRequest(
                        operation_type=op_type,
                        erase_mode=mode,
                        expected_tray_change_epoch=drv.tray_change_epoch,
                        expected_media_state_token=drv.media_state_token,
                        confirm_data_loss=True,
                    )
                    self.api.start_operation(req)
                    GLib.idle_add(self._toast, _("Operação na mídia regravável iniciada."))
                    GLib.idle_add(self._refresh_async, False)
                except Exception as exc:
                    GLib.idle_add(self._toast, str(exc))

            threading.Thread(target=worker, daemon=True).start()

        body = (
            _("O disco (%s — %s) contém dados que serão apagados permanentemente.")
            % (_profile_label(drv.media_profile), drv.volume_id or format_bytes(drv.used_bytes))
            if drv.has_data
            else _("Executar '%s' no disco %s inserido?") % (_erase_mode_label(mode), _profile_label(drv.media_profile))
        )
        self._confirm_destructive(_("Confirmar operação na mídia regravável?"), body, _("Confirmar"), execute)

    def _on_cancel_clicked(self) -> None:
        if not self._last_summary or not self._last_summary.active_operation:
            return
        op = self._last_summary.active_operation
        self._confirm_destructive(
            _("Interromper operação em andamento?"),
            _("Interromper uma gravação ou apagamento físico pode inutilizar mídias não regraváveis."),
            _("Interromper mesmo assim"),
            lambda: threading.Thread(
                target=lambda: self._cancel_worker(op.operation_id), daemon=True
            ).start(),
        )

    def _cancel_worker(self, op_id: str) -> None:
        try:
            self.api.cancel_operation(op_id, force_active=True)
            GLib.idle_add(self._toast, _("Solicitação de cancelamento enviada."))
        except Exception as exc:
            GLib.idle_add(self._toast, str(exc))

    # --- Read Disc actions ---

    def _load_disc_tree(self) -> None:
        def worker():
            try:
                tree = self.api.get_disc_tree()
                GLib.idle_add(self._render_disc_tree, tree.volume_id, tree.entries)
            except Exception as exc:
                GLib.idle_add(self._render_disc_tree_error, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _render_disc_tree_error(self, message: str) -> None:
        self.disc_files_list.set_visible(False)
        self.read_status_page.set_visible(True)
        self.read_status_page.set_title(_("Não foi possível ler o disco"))
        self.read_status_page.set_description(message)
        self.copy_selected_btn.set_sensitive(False)

    def _render_disc_tree(self, volume_id: Optional[str], entries: List[DiscTreeEntry]) -> None:
        self._disc_checks.clear()
        while True:
            child = self.disc_files_list.get_first_child()
            if child is None:
                break
            self.disc_files_list.remove(child)

        files = [e for e in entries if not e.is_dir]
        if not files:
            self.disc_files_list.set_visible(False)
            self.read_status_page.set_visible(True)
            self.read_status_page.set_title(_("Disco vazio"))
            self.read_status_page.set_description(_("Nenhum arquivo encontrado no disco inserido."))
            self.copy_selected_btn.set_sensitive(False)
            return

        self.read_status_page.set_visible(False)
        self.disc_files_list.set_visible(True)
        self.read_header_lbl.set_text(
            _("Conteúdo do disco: %s (%d arquivos)") % (volume_id or "ISO 9660", len(files))
        )
        for entry in files:
            row = Adw.ActionRow(title=entry.path, subtitle=format_bytes(entry.size_bytes))
            chk = Gtk.CheckButton(valign=Gtk.Align.CENTER)
            row.add_prefix(chk)
            self._disc_checks[entry.path] = chk
            self.disc_files_list.append(row)
        self.copy_selected_btn.set_sensitive(True)

    def _on_copy_selected_clicked(self) -> None:
        selected = [p for p, chk in self._disc_checks.items() if chk.get_active()]
        if not selected:
            self._toast(_("Marque ao menos um arquivo para copiar."))
            return
        default_name = Path(selected[0]).name if len(selected) == 1 else "arquivos_disco.zip"
        dlg = Gtk.FileDialog(title=_("Salvar arquivos copiados"), initial_name=default_name)
        dlg.save(self, None, lambda d, res: self._on_extract_dest_chosen(d, res, selected))

    def _on_extract_dest_chosen(self, dlg, result, selected: List[str]) -> None:
        try:
            gf = dlg.save_finish(result)
        except Exception:
            return
        dest = Path(gf.get_path())

        def worker():
            try:
                op = self.api.start_operation(
                    StartOperationRequest(operation_type=OperationType.EXTRACT_FILES, extract_paths=selected)
                )
                self._pending_download_op_id = op.operation_id
                self._pending_download_dest = dest
                GLib.idle_add(self._toast, _("Extraindo arquivos do disco..."))
            except Exception as exc:
                GLib.idle_add(self._toast, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_create_iso_clicked(self) -> None:
        vol = (self._last_summary.drive.volume_id or "disco") if self._last_summary else "disco"
        dlg = Gtk.FileDialog(title=_("Salvar imagem ISO do disco"), initial_name=f"{vol}.iso")
        dlg.save(self, None, self._on_iso_dest_chosen)

    def _on_iso_dest_chosen(self, dlg, result) -> None:
        try:
            gf = dlg.save_finish(result)
        except Exception:
            return
        dest = Path(gf.get_path())

        def worker():
            try:
                op = self.api.start_operation(StartOperationRequest(operation_type=OperationType.CREATE_ISO))
                self._pending_download_op_id = op.operation_id
                self._pending_download_dest = dest
                GLib.idle_add(self._toast, _("Gerando imagem ISO no servidor..."))
            except Exception as exc:
                GLib.idle_add(self._toast, str(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _download_artifact_async(self, op_id: str, dest: Path) -> None:
        def worker():
            try:
                self.api.download_artifact(op_id, dest, cleanup_after=True)
                GLib.idle_add(self._toast, _("Salvo com sucesso em: %s") % dest.name)
            except Exception as exc:
                GLib.idle_add(self._toast, str(exc))

        threading.Thread(target=worker, daemon=True).start()


class OpenBurnBoltDesktopApp(Adw.Application):
    def __init__(self, config_dir: Optional[Path] = None) -> None:
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.NON_UNIQUE)
        self._config_dir = config_dir

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        if CSS_PATH.exists():
            provider = Gtk.CssProvider()
            provider.load_from_path(str(CSS_PATH))
            display = Gdk.Display.get_default()
            if display is not None:
                Gtk.StyleContext.add_provider_for_display(
                    display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )

    def do_activate(self) -> None:
        win = self.props.active_window
        if win is None:
            win = OpenBurnBoltWindow(self, config_dir=self._config_dir)
        win.present()
