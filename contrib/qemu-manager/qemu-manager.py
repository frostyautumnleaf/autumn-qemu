#!/usr/bin/env python3
#
# QEMU Virtual Machine Manager
#
# Copyright (C) 2026 The QEMU Project developers
# SPDX-License-Identifier: GPL-2.0-or-later
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango


APP_ID = "org.qemu.QemuManager"
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
DATA_HOME = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
CONFIG_DIR = CONFIG_HOME / "qemu-manager" / "machines"
DATA_DIR = DATA_HOME / "qemu-manager" / "machines"
DEFAULT_HOSTMEM_GIB = 8
GPU_MODES = [
    "Vulkan (Venus) — fastest Linux path",
    "OpenGL (VirGL)",
    "Basic 2D display",
]
GUEST_TYPES = ["Linux", "Windows", "Other"]


def binary_path(name, override=None):
    candidates = []
    if override:
        candidates.append(Path(override).expanduser())
    candidates.append(Path(__file__).resolve().parents[2] / "build" / name)
    candidates.append(Path(__file__).resolve().parent / name)
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which(name)


def qmp_path(vm_id):
    runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
    runtime_dir = runtime_dir / f"qemu-manager-{os.getuid()}"
    runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return runtime_dir / f"{vm_id}.qmp"


def qmp_command(path, command):
    """Run one QMP command and return its result."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(2.0)
    try:
        sock.connect(str(path))
        stream = sock.makefile("rwb", buffering=0)
        greeting = json.loads(stream.readline().decode("utf-8"))
        if "QMP" not in greeting:
            raise RuntimeError("QEMU did not send a QMP greeting")

        next_id = 1

        def execute(name):
            nonlocal next_id
            command_id = next_id
            next_id += 1
            message = {"execute": name, "id": command_id}
            stream.write(json.dumps(message).encode("utf-8") + b"\r\n")
            while True:
                response = json.loads(stream.readline().decode("utf-8"))
                if response.get("id") != command_id:
                    continue
                if "error" in response:
                    raise RuntimeError(response["error"].get("desc", "QMP error"))
                return response.get("return")

        execute("qmp_capabilities")
        return execute(command)
    finally:
        sock.close()


def nvidia_driver_info():
    smi = shutil.which("nvidia-smi")
    if not smi:
        return None
    try:
        result = subprocess.run(
            [smi, "--query-gpu=name,driver_version", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=3,
            check=True,
        )
        return result.stdout.strip().splitlines()[0]
    except (OSError, subprocess.SubprocessError, IndexError):
        return None


def nvidia_vulkan_icd():
    for directory in (Path("/etc/vulkan/icd.d"), Path("/usr/share/vulkan/icd.d")):
        if directory.is_dir():
            for path in sorted(directory.glob("*.json")):
                if "nvidia" in path.name.lower():
                    return path
    return None


def host_cpu_vendor():
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("vendor_id"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return ""


def load_machines():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    machines = {}
    for path in CONFIG_DIR.glob("*.json"):
        try:
            machine = json.loads(path.read_text(encoding="utf-8"))
            if machine.get("id") and machine.get("name") and machine.get("disk"):
                machines[machine["id"]] = machine
        except (OSError, json.JSONDecodeError):
            continue
    return machines


def save_machine(machine):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    path = CONFIG_DIR / f"{machine['id']}.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(machine, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def label(text, css_class=None):
    widget = Gtk.Label(label=text)
    widget.set_xalign(0)
    if css_class:
        widget.add_css_class(css_class)
    return widget


def add_css():
    display = Gdk.Display.get_default()
    if not display:
        return
    css_file = Path(__file__).resolve().with_name("qemu-manager.css")
    if not css_file.is_file():
        css_file = Path(__file__).resolve().parents[1] / "share/qemu-manager/qemu-manager.css"
    if not css_file.is_file():
        return
    provider = Gtk.CssProvider()
    provider.load_from_path(str(css_file))
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )


class QemuManager(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.window = None

    def do_activate(self):
        if self.window is None:
            add_css()
            self.window = ManagerWindow(self)
        self.window.present()


class ManagerWindow(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="QEMU Virtual Machine Manager")
        self.set_default_size(1120, 760)
        self.set_size_request(860, 600)
        self.machines = load_machines()
        self.processes = {}
        self.selected_id = None
        self.qemu = binary_path(
            "qemu-system-x86_64", os.environ.get("QEMU_SYSTEM_X86_64")
        )
        self.qemu_img = binary_path("qemu-img", os.environ.get("QEMU_IMG"))

        self._build_ui()
        self._refresh_machine_list()
        if self.machines:
            first = self.machine_list.get_row_at_index(0)
            if first:
                self.machine_list.select_row(first)
        else:
            self._show_welcome()
        GLib.timeout_add_seconds(2, self._refresh_status)

    def default_graphics_index(self):
        if not self.qemu:
            return 2
        devices = self._qemu_help("-device")
        if (os.access("/dev/kvm", os.R_OK | os.W_OK)
                and nvidia_driver_info()
                and ("virtio-gpu-venus-pci" in devices or "virtio-gpu-gl-pci" in devices)):
            return 0
        if "virtio-gpu-gl-pci" in devices:
            return 1
        return 2

    def _build_ui(self):
        header = Gtk.HeaderBar()
        header.set_show_title_buttons(True)
        title = label("Virtual Machines", "title-4")
        header.set_title_widget(title)
        self.set_titlebar(header)

        root = Gtk.Paned.new(Gtk.Orientation.HORIZONTAL)
        root.set_position(330)
        root.set_shrink_start_child(False)
        root.set_resize_start_child(False)
        self.set_child(root)

        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        sidebar.set_margin_top(20)
        sidebar.set_margin_bottom(16)
        sidebar.set_margin_start(16)
        sidebar.set_margin_end(12)
        sidebar.set_size_request(270, -1)
        sidebar.append(label("YOUR MACHINES", "section-label"))

        self.create_button = Gtk.Button(label="Create a virtual machine")
        self.create_button.add_css_class("suggested-action")
        self.create_button.set_icon_name("list-add-symbolic")
        self.create_button.connect("clicked", self._open_wizard)
        sidebar.append(self.create_button)

        self.machine_list = Gtk.ListBox()
        self.machine_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.machine_list.add_css_class("navigation-sidebar")
        self.machine_list.connect("row-selected", self._on_machine_selected)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_child(self.machine_list)
        sidebar.append(scroller)

        footer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        footer.add_css_class("host-status")
        footer.append(label(self._host_summary(), "caption"))
        sidebar.append(footer)
        root.set_start_child(sidebar)

        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.content.set_margin_top(24)
        self.content.set_margin_bottom(24)
        self.content.set_margin_start(28)
        self.content.set_margin_end(28)
        root.set_end_child(self.content)

    def _host_summary(self):
        kvm = "KVM available" if os.access("/dev/kvm", os.R_OK | os.W_OK) else "KVM unavailable"
        gpu = nvidia_driver_info()
        if gpu:
            return f"{kvm} · NVIDIA {gpu}"
        if shutil.which("nvidia-smi"):
            return f"{kvm} · NVIDIA driver not responding"
        return f"{kvm} · NVIDIA driver not detected"

    def _refresh_machine_list(self):
        child = self.machine_list.get_first_child()
        while child:
            next_child = child.get_next_sibling()
            self.machine_list.remove(child)
            child = next_child

        for machine in sorted(self.machines.values(), key=lambda item: item["name"].lower()):
            row = Gtk.ListBoxRow()
            row.machine_id = machine["id"]
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            box.set_margin_top(9)
            box.set_margin_bottom(9)
            box.set_margin_start(10)
            box.set_margin_end(10)
            image = Gtk.Image.new_from_icon_name("computer-symbolic")
            image.set_pixel_size(20)
            box.append(image)
            labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
            labels.set_hexpand(True)
            labels.append(label(machine["name"], "machine-name"))
            status = "Running" if self._is_running(machine) else machine.get("guest", "Linux")
            labels.append(label(status, "caption"))
            box.append(labels)
            row.set_child(box)
            self.machine_list.append(row)
            if row.machine_id == self.selected_id:
                self.machine_list.select_row(row)

    def _clear_content(self):
        child = self.content.get_first_child()
        while child:
            next_child = child.get_next_sibling()
            self.content.remove(child)
            child = next_child

    def _show_welcome(self):
        self.selected_id = None
        self._clear_content()
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        page.set_valign(Gtk.Align.CENTER)
        page.set_halign(Gtk.Align.CENTER)
        page.set_margin_start(40)
        page.set_margin_end(40)
        icon = Gtk.Image.new_from_icon_name("computer-symbolic")
        icon.set_pixel_size(72)
        icon.add_css_class("welcome-icon")
        page.append(icon)
        page.append(label("Run your systems in QEMU", "title-1"))
        subtitle = label(
            "Create a machine, choose its resources, and start it from one place.",
            "dim-label",
        )
        subtitle.set_justify(Gtk.Justification.CENTER)
        page.append(subtitle)
        create = Gtk.Button(label="Create your first virtual machine")
        create.add_css_class("suggested-action")
        create.set_halign(Gtk.Align.CENTER)
        create.connect("clicked", self._open_wizard)
        page.append(create)
        self.content.append(page)

    def _on_machine_selected(self, _listbox, row):
        if row is None:
            return
        self.selected_id = row.machine_id
        self._show_machine(self.machines[self.selected_id])

    def _show_machine(self, machine):
        self._clear_content()
        running = self._is_running(machine)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        top.set_margin_bottom(18)
        icon = Gtk.Image.new_from_icon_name("computer-symbolic")
        icon.set_pixel_size(42)
        top.append(icon)
        heading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        heading.set_hexpand(True)
        heading.append(label(machine["name"], "title-1"))
        heading.append(label(
            f"{machine.get('guest', 'Linux')} · {'Running' if running else 'Powered off'}",
            "dim-label",
        ))
        top.append(heading)
        if running:
            stop = Gtk.Button(label="Shut down")
            stop.connect("clicked", lambda _button: self._stop_vm(machine))
            top.append(stop)
        else:
            start = Gtk.Button(label="Start")
            start.add_css_class("suggested-action")
            start.connect("clicked", lambda _button: self._start_vm(machine))
            top.append(start)
        self.content.append(top)

        specs = Gtk.Grid()
        specs.set_row_spacing(12)
        specs.set_column_spacing(28)
        specs.add_css_class("info-card")
        specs.attach(label("PROCESSORS", "section-label"), 0, 0, 1, 1)
        specs.attach(label(str(machine.get("vcpus", 4)), "title-3"), 0, 1, 1, 1)
        specs.attach(label("MEMORY", "section-label"), 1, 0, 1, 1)
        specs.attach(label(f"{machine.get('memory_gib', 8)} GiB", "title-3"), 1, 1, 1, 1)
        specs.attach(label("STORAGE", "section-label"), 2, 0, 1, 1)
        specs.attach(label(f"{machine.get('disk_size_gib', 64)} GiB", "title-3"), 2, 1, 1, 1)
        self.content.append(specs)

        graphics = machine.get("graphics", "basic")
        graphics_name = {
            "venus": "Vulkan acceleration (Venus)",
            "virgl": "OpenGL acceleration (VirGL)",
            "basic": "Basic 2D display",
        }.get(graphics, graphics)
        self.content.append(label("Graphics settings", "title-3"))
        graphics_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        graphics_dropdown = Gtk.DropDown.new_from_strings(GPU_MODES)
        graphics_index = {"venus": 0, "virgl": 1, "basic": 2}.get(graphics, 2)
        graphics_dropdown.set_selected(graphics_index)
        graphics_dropdown.set_hexpand(True)
        graphics_dropdown.set_sensitive(not running and machine.get("guest") == "Linux")
        hostmem_spin = Gtk.SpinButton.new_with_range(1, 8, 1)
        hostmem_spin.set_value(machine.get("hostmem_gib", DEFAULT_HOSTMEM_GIB))
        hostmem_spin.set_tooltip_text("Guest-visible shared GPU memory window in GiB")
        hostmem_spin.set_sensitive(
            not running and machine.get("guest") == "Linux" and graphics != "basic"
        )

        def update_hostmem_sensitivity(dropdown, _pspec):
            hostmem_spin.set_sensitive(
                not running and machine.get("guest") == "Linux"
                and dropdown.get_selected() != 2
            )

        graphics_dropdown.connect("notify::selected", update_hostmem_sensitivity)
        apply_graphics = Gtk.Button(label="Apply")
        apply_graphics.set_sensitive(not running and machine.get("guest") == "Linux")
        apply_graphics.connect(
            "clicked",
            lambda _button: self._set_graphics(
                machine,
                graphics_dropdown.get_selected(),
                hostmem_spin.get_value_as_int(),
            ),
        )
        graphics_box.append(graphics_dropdown)
        graphics_box.append(hostmem_spin)
        graphics_box.append(apply_graphics)
        self.content.append(graphics_box)
        self.content.append(label(f"Current mode: {graphics_name}", "dim-label"))
        if graphics == "venus":
            note = label(
                "The guest uses Vulkan through VirtIO. The host NVIDIA driver stays active; "
                "the guest does not receive CUDA or the NVIDIA PCI device.",
                "info-note",
            )
            note.set_wrap(True)
            self.content.append(note)

        media = machine.get("iso_path") if machine.get("use_install_media", True) else None
        self.content.append(label("Installation media", "title-3"))
        if media and Path(media).is_file():
            self.content.append(label(media, "dim-label"))
            eject = Gtk.Button(label="Eject installer on next start")
            eject.set_halign(Gtk.Align.START)
            eject.connect("clicked", lambda _button: self._toggle_installer(machine, False))
            if running:
                eject.set_sensitive(False)
            self.content.append(eject)
        else:
            self.content.append(label("No installer attached", "dim-label"))

        disk = label(f"Disk image\n{machine['disk']}", "dim-label")
        disk.set_wrap(True)
        disk.set_margin_top(12)
        self.content.append(disk)
        log_button = Gtk.Button(label="Open QEMU log")
        log_button.set_halign(Gtk.Align.START)
        log_button.set_margin_top(8)
        log_button.connect("clicked", lambda _button: self._open_log(machine))
        self.content.append(log_button)

        spacer = Gtk.Box()
        spacer.set_vexpand(True)
        self.content.append(spacer)
        delete = Gtk.Button(label="Delete virtual machine")
        delete.add_css_class("destructive-action")
        delete.set_halign(Gtk.Align.START)
        delete.connect("clicked", lambda _button: self._confirm_delete(machine))
        self.content.append(delete)

    def _is_running(self, machine):
        process = self.processes.get(machine["id"])
        if process is not None and process.poll() is None:
            return True
        try:
            result = qmp_command(qmp_path(machine["id"]), "query-status")
            return bool(result and result.get("running"))
        except (OSError, ValueError, RuntimeError, socket.timeout):
            return False

    def _refresh_status(self):
        if self.selected_id in self.machines:
            machine = self.machines[self.selected_id]
            if self._is_running(machine):
                self._show_machine(machine)
        self._refresh_machine_list()
        return GLib.SOURCE_CONTINUE

    def _toggle_installer(self, machine, enabled):
        machine["use_install_media"] = enabled
        save_machine(machine)
        self._show_machine(machine)

    def _open_log(self, machine):
        path = DATA_DIR / machine["id"] / "qemu.log"
        if path.exists():
            Gio.AppInfo.launch_default_for_uri(path.as_uri(), None)
        else:
            self._message("No log yet", "Start the virtual machine to create its log.")

    def _confirm_delete(self, machine):
        if self._is_running(machine):
            self._message("Machine is running", "Shut down the virtual machine before deleting it.")
            return
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            buttons=Gtk.ButtonsType.NONE,
            text=f"Delete {machine['name']}?",
        )
        dialog.format_secondary_text("This removes its saved settings and virtual disk image.")
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dialog.add_button("Delete", Gtk.ResponseType.ACCEPT)

        def response(dlg, result):
            dlg.destroy()
            if result != Gtk.ResponseType.ACCEPT:
                return
            self.machines.pop(machine["id"], None)
            (CONFIG_DIR / f"{machine['id']}.json").unlink(missing_ok=True)
            shutil.rmtree(DATA_DIR / machine["id"], ignore_errors=True)
            self.selected_id = None
            self._refresh_machine_list()
            if self.machines:
                first = self.machine_list.get_row_at_index(0)
                if first:
                    self.machine_list.select_row(first)
            else:
                self._show_welcome()

        dialog.connect("response", response)
        dialog.present()

    def _open_wizard(self, _button):
        WizardWindow(self).present()

    def _message(self, title, message, kind=Gtk.MessageType.INFO):
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=kind,
            buttons=Gtk.ButtonsType.CLOSE,
            text=title,
        )
        dialog.format_secondary_text(message)
        dialog.connect("response", lambda dlg, _response: dlg.destroy())
        dialog.present()

    def _validate_graphics(self, guest, graphics, hostmem_gib):
        if guest != "Linux" and graphics != "basic":
            raise RuntimeError("Venus and VirGL acceleration are available for Linux guests.")
        if graphics == "venus":
            if not os.access("/dev/kvm", os.R_OK | os.W_OK):
                raise RuntimeError("Vulkan Venus acceleration requires access to KVM (/dev/kvm).")
            self._venus_device(hostmem_gib)
            self._display_option(True)
        elif graphics == "virgl":
            devices = self._qemu_help("-device")
            if "virtio-gpu-gl-pci" not in devices:
                raise RuntimeError("This QEMU build has no VirGL VirtIO GPU device.")
            self._display_option(True)
        else:
            self._display_option(False)

    def _set_graphics(self, machine, selected, hostmem_gib):
        if self._is_running(machine):
            self._message(
                "Machine is running",
                "Shut down the machine before changing its graphics settings.",
            )
            return
        graphics = ["venus", "virgl", "basic"][selected]
        try:
            self._validate_graphics(machine.get("guest", "Linux"), graphics, hostmem_gib)
        except (OSError, RuntimeError) as error:
            self._message("Graphics setting is unavailable", str(error), Gtk.MessageType.ERROR)
            return
        machine["graphics"] = graphics
        machine["hostmem_gib"] = hostmem_gib
        save_machine(machine)
        self._show_machine(machine)

    def create_machine(self, values):
        if not self.qemu:
            raise RuntimeError(
                "Could not find qemu-system-x86_64. Set QEMU_SYSTEM_X86_64 or install QEMU."
            )
        if not self.qemu_img:
            raise RuntimeError("Could not find qemu-img. Set QEMU_IMG or install qemu-img.")
        self._validate_graphics(
            values["guest"], values["graphics"], values["hostmem_gib"]
        )

        machine_id = str(uuid.uuid4())
        machine_dir = DATA_DIR / machine_id
        machine_dir.mkdir(mode=0o700, parents=True)
        disk = machine_dir / "disk.qcow2"
        disk_size = f"{values['disk_size_gib']}G"
        result = subprocess.run(
            [self.qemu_img, "create", "-f", "qcow2", str(disk), disk_size],
            capture_output=True,
            text=True,
        )
        if result.returncode:
            shutil.rmtree(machine_dir, ignore_errors=True)
            raise RuntimeError(result.stderr.strip() or "qemu-img could not create the disk.")

        machine = {
            "id": machine_id,
            "name": values["name"],
            "guest": values["guest"],
            "vcpus": values["vcpus"],
            "memory_gib": values["memory_gib"],
            "disk_size_gib": values["disk_size_gib"],
            "disk": str(disk),
            "iso_path": values["iso_path"],
            "use_install_media": bool(values["iso_path"]),
            "graphics": values["graphics"],
            "hostmem_gib": values["hostmem_gib"],
            "created": int(time.time()),
        }
        save_machine(machine)
        self.machines[machine_id] = machine
        self.selected_id = machine_id
        self._refresh_machine_list()
        self._show_machine(machine)
        if values["start_after_create"]:
            self._start_vm(machine)

    def _command_for(self, machine):
        if not self.qemu:
            raise RuntimeError("QEMU executable was not found.")
        running_kvm = os.access("/dev/kvm", os.R_OK | os.W_OK)
        args = [
            self.qemu,
            "-name", machine["name"],
            "-machine", "q35",
            "-accel", "kvm,honor-guest-pat=on" if (
                running_kvm and machine.get("graphics") == "venus"
                and host_cpu_vendor() == "GenuineIntel" and nvidia_driver_info()
            ) else ("kvm" if running_kvm else "tcg,thread=multi"),
            "-cpu", "host" if running_kvm else "max",
            "-smp", f"sockets=1,cores={machine['vcpus']},threads=1",
            "-m", f"{machine['memory_gib']}G",
            "-netdev", "user,id=net0",
            "-device", "virtio-net-pci,netdev=net0",
            "-drive", f"file={machine['disk']},if=virtio,format=qcow2",
            "-qmp", f"unix:{qmp_path(machine['id'])},server=on,wait=off",
        ]

        installer = machine.get("iso_path") if machine.get("use_install_media", True) else None
        if installer and Path(installer).is_file():
            args.extend(["-cdrom", installer, "-boot", "order=d,c"])
        else:
            args.extend(["-boot", "order=c"])

        graphics = machine.get("graphics", "basic")
        if machine.get("guest") == "Linux":
            if graphics == "venus":
                args.extend([
                    "-vga", "none",
                    "-device", self._venus_device(
                        machine.get("hostmem_gib", DEFAULT_HOSTMEM_GIB)
                    ),
                    "-display", self._display_option(True),
                ])
            elif graphics == "virgl":
                args.extend([
                    "-vga", "none",
                    "-device",
                    f"virtio-gpu-gl-pci,hostmem={machine.get('hostmem_gib', DEFAULT_HOSTMEM_GIB)}G,blob=on",
                    "-display", self._display_option(True),
                ])
            else:
                args.extend([
                    "-vga", "none", "-device", "virtio-gpu-pci",
                    "-display", self._display_option(False),
                ])
        else:
            args.extend(["-display", self._display_option(False)])
        return args

    def _qemu_help(self, option):
        try:
            result = subprocess.run(
                [self.qemu, option, "help"], capture_output=True, text=True, timeout=5
            )
            return result.stdout + result.stderr
        except (OSError, subprocess.SubprocessError):
            return ""

    def _venus_device(self, hostmem_gib):
        devices = self._qemu_help("-device")
        if "virtio-gpu-venus-pci" in devices:
            return f"virtio-gpu-venus-pci,hostmem={hostmem_gib}G"
        if "virtio-gpu-gl-pci" in devices:
            return f"virtio-gpu-gl-pci,hostmem={hostmem_gib}G,blob=on,venus=on"
        raise RuntimeError(
            "This QEMU build has no Venus-capable VirtIO GPU. Rebuild with "
            "--enable-opengl --enable-virglrenderer and virglrenderer 1.0+."
        )

    def _display_option(self, gl):
        available = self._qemu_help("-display").lower()
        backend = None
        for candidate in ("gtk", "sdl"):
            if re.search(rf"(^|\W){candidate}(\W|$)", available):
                backend = candidate
                break
        if not backend:
            raise RuntimeError("QEMU was built without a GTK or SDL display backend.")
        if gl:
            return f"{backend},gl=on,show-cursor=on"
        return backend

    def _start_vm(self, machine):
        if self._is_running(machine):
            return
        try:
            args = self._command_for(machine)
        except (OSError, RuntimeError) as error:
            self._message("Could not start virtual machine", str(error), Gtk.MessageType.ERROR)
            return

        socket_path = qmp_path(machine["id"])
        if socket_path.exists():
            try:
                qmp_command(socket_path, "query-status")
                self._message("Machine is already running", machine["name"])
                return
            except (OSError, ValueError, RuntimeError, socket.timeout):
                socket_path.unlink(missing_ok=True)

        log_path = DATA_DIR / machine["id"] / "qemu.log"
        log = open(log_path, "ab", buffering=0)
        env = os.environ.copy()
        nvidia_icd = nvidia_vulkan_icd()
        if (machine.get("graphics") == "venus" and nvidia_icd
                and not env.get("VK_DRIVER_FILES") and not env.get("VK_ICD_FILENAMES")):
            env.setdefault("VK_DRIVER_FILES", str(nvidia_icd))
        try:
            process = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=env,
            )
        except OSError as error:
            log.close()
            self._message("Could not start QEMU", str(error), Gtk.MessageType.ERROR)
            return
        log.close()
        self.processes[machine["id"]] = process
        GLib.timeout_add(2000, self._check_startup, machine["id"])
        self._refresh_machine_list()
        self._show_machine(machine)

    def _check_startup(self, machine_id):
        process = self.processes.get(machine_id)
        if process is None:
            return GLib.SOURCE_REMOVE
        code = process.poll()
        if code is not None:
            self._refresh_machine_list()
            machine = self.machines.get(machine_id)
            if machine and self.selected_id == machine_id:
                self._show_machine(machine)
            log_path = DATA_DIR / machine_id / "qemu.log"
            try:
                output = log_path.read_text(errors="replace")[-5000:]
            except OSError:
                output = ""
            self._message(
                "QEMU exited during startup",
                f"Exit code: {code}\n\n{output or 'See the QEMU log for details.'}",
                Gtk.MessageType.ERROR,
            )
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_REMOVE

    def _stop_vm(self, machine):
        def shutdown():
            try:
                qmp_command(qmp_path(machine["id"]), "system_powerdown")
                GLib.idle_add(self._message, "Shutdown requested", machine["name"])
            except (OSError, ValueError, RuntimeError, socket.timeout) as error:
                GLib.idle_add(
                    self._message,
                    "Could not request shutdown",
                    str(error),
                    Gtk.MessageType.ERROR,
                )
            GLib.idle_add(self._refresh_status_once)

        threading.Thread(target=shutdown, daemon=True).start()

    def _refresh_status_once(self):
        self._refresh_status()
        return GLib.SOURCE_REMOVE


class WizardWindow(Gtk.Window):
    PAGES = ["setup", "resources", "graphics", "review"]

    def __init__(self, manager):
        super().__init__(title="Create a virtual machine", transient_for=manager, modal=True)
        self.manager = manager
        self.set_default_size(720, 600)
        self.set_resizable(False)
        self.page = 0
        self.iso_path = None

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        outer.set_margin_top(20)
        outer.set_margin_bottom(16)
        outer.set_margin_start(24)
        outer.set_margin_end(24)
        self.set_child(outer)

        top = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        top.append(label("Create a virtual machine", "title-1"))
        self.step_label = label("Step 1 of 4 · Basics", "dim-label")
        top.append(self.step_label)
        outer.append(top)

        self.progress = Gtk.ProgressBar()
        self.progress.set_fraction(0.25)
        self.progress.set_margin_top(12)
        self.progress.set_margin_bottom(16)
        outer.append(self.progress)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self.stack.set_vexpand(True)
        self._build_setup_page()
        self._build_resources_page()
        self._build_graphics_page()
        self._build_review_page()
        outer.append(self.stack)

        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        footer.set_halign(Gtk.Align.END)
        footer.set_margin_top(16)
        self.back_button = Gtk.Button(label="Back")
        self.back_button.connect("clicked", self._back)
        footer.append(self.back_button)
        self.next_button = Gtk.Button(label="Continue")
        self.next_button.add_css_class("suggested-action")
        self.next_button.connect("clicked", self._next)
        footer.append(self.next_button)
        outer.append(footer)

    def _form(self):
        grid = Gtk.Grid()
        grid.set_row_spacing(14)
        grid.set_column_spacing(18)
        grid.set_valign(Gtk.Align.START)
        grid.set_margin_top(4)
        return grid

    def _row(self, grid, row, title, widget, description=None):
        heading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        heading.append(label(title, "form-title"))
        if description:
            heading.append(label(description, "caption"))
        grid.attach(heading, 0, row, 1, 1)
        widget.set_hexpand(True)
        grid.attach(widget, 1, row, 1, 1)

    def _build_setup_page(self):
        grid = self._form()
        self.name_entry = Gtk.Entry()
        self.name_entry.set_text("Linux VM")
        self.name_entry.set_placeholder_text("For example, Fedora Gaming")
        self._row(grid, 0, "Name", self.name_entry, "This is shown in your machine list.")

        self.guest_dropdown = Gtk.DropDown.new_from_strings(GUEST_TYPES)
        self.guest_dropdown.set_selected(0)
        self.guest_dropdown.connect("notify::selected", self._guest_changed)
        self._row(grid, 1, "Operating system", self.guest_dropdown,
                  "Choose the system you plan to install.")

        iso_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.iso_label = label("No installation image selected", "dim-label")
        self.iso_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.iso_label.set_hexpand(True)
        iso_box.append(self.iso_label)
        iso_button = Gtk.Button(label="Choose ISO…")
        iso_button.connect("clicked", self._choose_iso)
        iso_box.append(iso_button)
        self._row(grid, 2, "Installer image", iso_box,
                  "You can also create an empty machine and install later.")
        self.stack.add_named(grid, "setup")

    def _build_resources_page(self):
        grid = self._form()
        cpu_count = max(2, min(os.cpu_count() or 4, 64))
        self.cpu_spin = Gtk.SpinButton.new_with_range(1, cpu_count, 1)
        self.cpu_spin.set_value(min(4, cpu_count))
        self._row(grid, 0, "Processors", self.cpu_spin,
                  f"Up to {cpu_count} logical CPUs are available on this host.")

        self.memory_spin = Gtk.SpinButton.new_with_range(1, 512, 1)
        self.memory_spin.set_value(8)
        self._row(grid, 1, "Memory", self.memory_spin,
                  "GiB assigned to the guest while it is running.")

        self.disk_spin = Gtk.SpinButton.new_with_range(8, 2048, 8)
        self.disk_spin.set_value(64)
        self._row(grid, 2, "Disk size", self.disk_spin,
                  "Sparse qcow2 image; host storage grows as it is used.")

        available = label(self._available_memory_note(), "info-note")
        available.set_wrap(True)
        grid.attach(available, 0, 3, 2, 1)
        self.stack.add_named(grid, "resources")

    def _available_memory_note(self):
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    gib = int(line.split()[1]) / 1024 / 1024
                    return (
                        f"About {gib:.1f} GiB of host memory is available right now. "
                        "Leave enough for the host desktop."
                    )
        except (OSError, ValueError):
            pass
        return "Leave enough memory for the host desktop and other applications."

    def _build_graphics_page(self):
        grid = self._form()
        self.graphics_dropdown = Gtk.DropDown.new_from_strings(GPU_MODES)
        self.graphics_dropdown.set_selected(self.manager.default_graphics_index())
        self.graphics_dropdown.connect("notify::selected", self._graphics_changed)
        self._row(grid, 0, "Graphics mode", self.graphics_dropdown,
                  "Use the host NVIDIA GPU without detaching it from the desktop.")

        self.hostmem_spin = Gtk.SpinButton.new_with_range(1, 8, 1)
        self.hostmem_spin.set_value(DEFAULT_HOSTMEM_GIB)
        self._row(grid, 1, "GPU memory window", self.hostmem_spin,
                  "Guest-visible shared memory window. 8 GiB is the default.")

        self.graphics_note = label(
            "Venus provides Vulkan to Linux guests through the host Vulkan driver. "
            "It does not install an NVIDIA guest driver or expose CUDA.",
            "info-note",
        )
        self.graphics_note.set_wrap(True)
        grid.attach(self.graphics_note, 0, 2, 2, 1)

        readiness = label(self._graphics_requirements(), "caption")
        readiness.set_wrap(True)
        grid.attach(readiness, 0, 3, 2, 1)
        self.stack.add_named(grid, "graphics")

    def _graphics_requirements(self):
        if not os.access("/dev/kvm", os.R_OK | os.W_OK):
            return (
                "KVM is unavailable. Vulkan Venus requires KVM; add your user to "
                "the system's KVM group and log in again."
            )
        driver = nvidia_driver_info()
        if driver:
            return (
                f"Detected NVIDIA GPU: {driver}. Venus requires driver 570.86 or newer, "
                "Linux 6.13 or newer, and a Venus-enabled virglrenderer build."
            )
        return (
            "Venus requires Linux 6.13+, NVIDIA driver 570.86+, and a virglrenderer "
            "build with Venus support. Choose OpenGL or Basic 2D if these are unavailable."
        )

    def _graphics_changed(self, dropdown, _pspec):
        guest_name = GUEST_TYPES[self.guest_dropdown.get_selected()]
        mode = dropdown.get_selected()
        if guest_name != "Linux" and mode != 2:
            dropdown.set_selected(2)
            self.graphics_note.set_text(
                "The accelerated Venus and VirGL guest drivers are Linux Mesa drivers. "
                "Use Basic 2D for this guest type."
            )
            return
        self.hostmem_spin.set_sensitive(mode != 2)
        if mode == 0:
            self.graphics_note.set_text(
                "Venus provides Vulkan to Linux guests through the host Vulkan driver. "
                "It does not install an NVIDIA guest driver or expose CUDA."
            )
        elif mode == 1:
            self.graphics_note.set_text(
                "VirGL translates guest OpenGL to the host OpenGL driver. CUDA and "
                "the NVIDIA PCI device are not exposed."
            )
        else:
            self.graphics_note.set_text(
                "Basic 2D uses a compatible virtual display. The guest renders 3D in software."
            )

    def _guest_changed(self, dropdown, _pspec):
        if (GUEST_TYPES[dropdown.get_selected()] != "Linux"
                and self.graphics_dropdown.get_selected() != 2):
            self.graphics_dropdown.set_selected(2)

    def _build_review_page(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.review_label = label("", "body")
        self.review_label.set_wrap(True)
        self.review_label.set_selectable(True)
        box.append(self.review_label)
        self.start_after = Gtk.CheckButton(label="Start the machine after creating it")
        self.start_after.set_active(True)
        box.append(self.start_after)
        note = label(
            "You can change the installer and delete the machine from its details page.",
            "caption",
        )
        note.set_wrap(True)
        box.append(note)
        self.stack.add_named(box, "review")

    def _choose_iso(self, _button):
        dialog = Gtk.FileChooserNative.new(
            "Choose an installation ISO", self, Gtk.FileChooserAction.OPEN, "Open", "Cancel"
        )
        iso_filter = Gtk.FileFilter()
        iso_filter.set_name("ISO images")
        iso_filter.add_pattern("*.iso")
        iso_filter.add_pattern("*.ISO")
        dialog.add_filter(iso_filter)

        def response(chooser, result):
            if result == Gtk.ResponseType.ACCEPT:
                file = chooser.get_file()
                if file and file.get_path():
                    self.iso_path = file.get_path()
                    self.iso_label.set_text(Path(self.iso_path).name)
                    self.iso_label.set_tooltip_text(self.iso_path)
            chooser.destroy()

        dialog.connect("response", response)
        dialog.show()

    def _guest(self):
        return GUEST_TYPES[self.guest_dropdown.get_selected()]

    def _values(self):
        name = self.name_entry.get_text().strip()
        if not name or len(name) > 64 or not re.fullmatch(r"[\w .()-]+", name):
            raise ValueError(
                "Use a name of 1–64 letters, numbers, spaces, dots, brackets, or dashes."
            )
        if self.iso_path and not Path(self.iso_path).is_file():
            raise ValueError("The selected installation ISO can no longer be found.")
        guest = self._guest()
        mode = self.graphics_dropdown.get_selected()
        graphics = ["venus", "virgl", "basic"][mode]
        if guest != "Linux":
            graphics = "basic"
        return {
            "name": name,
            "guest": guest,
            "vcpus": self.cpu_spin.get_value_as_int(),
            "memory_gib": self.memory_spin.get_value_as_int(),
            "disk_size_gib": self.disk_spin.get_value_as_int(),
            "iso_path": self.iso_path,
            "graphics": graphics,
            "hostmem_gib": self.hostmem_spin.get_value_as_int(),
            "start_after_create": self.start_after.get_active(),
        }

    def _update_review(self):
        try:
            values = self._values()
        except ValueError as error:
            self._show_error(str(error))
            return False
        graphics = {
            "venus": "Vulkan (Venus)",
            "virgl": "OpenGL (VirGL)",
            "basic": "Basic 2D",
        }[values["graphics"]]
        installer = values["iso_path"] or "None"
        self.review_label.set_text(
            f"{values['name']}\n\n"
            f"Guest: {values['guest']}\n"
            f"Processors: {values['vcpus']}\n"
            f"Memory: {values['memory_gib']} GiB\n"
            f"Disk: {values['disk_size_gib']} GiB qcow2\n"
            f"Graphics: {graphics}\n"
            f"Installer: {installer}"
        )
        return True

    def _show_error(self, text):
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.ERROR,
            buttons=Gtk.ButtonsType.CLOSE,
            text="Check these settings",
        )
        dialog.format_secondary_text(text)
        dialog.connect("response", lambda dlg, _response: dlg.destroy())
        dialog.present()

    def _next(self, _button):
        if self.page == 2 and not self._update_review():
            return
        if self.page < len(self.PAGES) - 1:
            self.page += 1
            self._show_page()
            if self.page == len(self.PAGES) - 1:
                self.next_button.set_label("Create machine")
        else:
            try:
                values = self._values()
                values["start_after_create"] = self.start_after.get_active()
                self.manager.create_machine(values)
                self.destroy()
            except (OSError, RuntimeError, ValueError) as error:
                self._show_error(str(error))

    def _back(self, _button):
        if self.page > 0:
            self.page -= 1
            self._show_page()
            self.next_button.set_label("Continue")

    def _show_page(self):
        names = ["Basics", "Resources", "Graphics", "Review"]
        self.stack.set_visible_child_name(self.PAGES[self.page])
        self.step_label.set_text(f"Step {self.page + 1} of {len(self.PAGES)} · {names[self.page]}")
        self.progress.set_fraction((self.page + 1) / len(self.PAGES))
        self.back_button.set_sensitive(self.page > 0)


def main():
    app = QemuManager()
    return app.run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
