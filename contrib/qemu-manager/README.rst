QEMU Virtual Machine Manager
============================

This optional GTK 4 application provides a VM list, a guided creation wizard,
resource controls, installation media selection, and start/shutdown actions.
It launches the QEMU binaries installed with this build or found in ``PATH``.

To build and install it on Arch Linux or Ubuntu, install GTK 4.10 or newer,
PyGObject GTK 4 bindings, and the normal QEMU build dependencies, then configure
QEMU with::

  ./configure -Dqemu_manager=enabled --enable-opengl --enable-virglrenderer \
      --enable-gtk --target-list=x86_64-softmmu
  ninja -C build
  sudo ninja -C build install

The application uses KVM when the current user can access ``/dev/kvm`` and
falls back to multi-threaded TCG otherwise. Vulkan Venus is available for Linux
guests when the host kernel, NVIDIA driver, QEMU, and virglrenderer meet the
requirements in ``docs/system/devices/virtio/virtio-gpu.rst``. The guest uses
Vulkan through VirtIO; the guest does not receive the NVIDIA PCI function or
CUDA.

Set ``QEMU_SYSTEM_X86_64`` or ``QEMU_IMG`` to use binaries outside ``PATH``.
Machine settings are saved under ``~/.config/qemu-manager`` and sparse disks
under ``~/.local/share/qemu-manager`` (or their XDG equivalents).
