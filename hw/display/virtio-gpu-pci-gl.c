/*
 * Virtio video device
 *
 * Copyright Red Hat
 *
 * Authors:
 *  Dave Airlie
 *
 * This work is licensed under the terms of the GNU GPL, version 2 or later.
 * See the COPYING file in the top-level directory.
 *
 */

#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/module.h"
#include "hw/pci/pci.h"
#include "hw/core/qdev-properties.h"
#include "hw/virtio/virtio.h"
#include "hw/virtio/virtio-bus.h"
#include "hw/virtio/virtio-gpu-pci.h"
#include "qom/object.h"
#include <virglrenderer.h>

#define TYPE_VIRTIO_GPU_GL_PCI "virtio-gpu-gl-pci"
typedef struct VirtIOGPUGLPCI VirtIOGPUGLPCI;
DECLARE_INSTANCE_CHECKER(VirtIOGPUGLPCI, VIRTIO_GPU_GL_PCI,
                         TYPE_VIRTIO_GPU_GL_PCI)

struct VirtIOGPUGLPCI {
    VirtIOGPUPCIBase parent_obj;
    VirtIOGPUGL vdev;
};

static void virtio_gpu_gl_initfn(Object *obj)
{
    VirtIOGPUGLPCI *dev = VIRTIO_GPU_GL_PCI(obj);

    virtio_instance_init_common(obj, &dev->vdev, sizeof(dev->vdev),
                                TYPE_VIRTIO_GPU_GL);
    VIRTIO_GPU_PCI_BASE(obj)->vgpu = VIRTIO_GPU_BASE(&dev->vdev);
}

static const VirtioPCIDeviceTypeInfo virtio_gpu_gl_pci_info = {
    .generic_name = TYPE_VIRTIO_GPU_GL_PCI,
    .parent = TYPE_VIRTIO_GPU_PCI_BASE,
    .instance_size = sizeof(VirtIOGPUGLPCI),
    .instance_init = virtio_gpu_gl_initfn,
};
module_obj(TYPE_VIRTIO_GPU_GL_PCI);
module_kconfig(VIRTIO_PCI);

#if VIRGL_VERSION_MAJOR >= 1
#define TYPE_VIRTIO_GPU_VENUS_PCI "virtio-gpu-venus-pci"
typedef struct VirtIOGPUVenusPCI VirtIOGPUVenusPCI;
DECLARE_INSTANCE_CHECKER(VirtIOGPUVenusPCI, VIRTIO_GPU_VENUS_PCI,
                         TYPE_VIRTIO_GPU_VENUS_PCI)

struct VirtIOGPUVenusPCI {
    VirtIOGPUPCIBase parent_obj;
    VirtIOGPUGL vdev;
};

static void virtio_gpu_venus_pci_initfn(Object *obj)
{
    VirtIOGPUVenusPCI *dev = VIRTIO_GPU_VENUS_PCI(obj);
    VirtIOGPU *gpu;

    virtio_instance_init_common(obj, &dev->vdev, sizeof(dev->vdev),
                                TYPE_VIRTIO_GPU_GL);
    gpu = VIRTIO_GPU(&dev->vdev);
    gpu->parent_obj.conf.flags |= (1 << VIRTIO_GPU_FLAG_BLOB_ENABLED) |
                                  (1 << VIRTIO_GPU_FLAG_VENUS_ENABLED);
    gpu->parent_obj.conf.hostmem = 8 * GiB;
    VIRTIO_GPU_PCI_BASE(obj)->vgpu = VIRTIO_GPU_BASE(gpu);
}

static const VirtioPCIDeviceTypeInfo virtio_gpu_venus_pci_info = {
    .generic_name = TYPE_VIRTIO_GPU_VENUS_PCI,
    .parent = TYPE_VIRTIO_GPU_PCI_BASE,
    .instance_size = sizeof(VirtIOGPUVenusPCI),
    .instance_init = virtio_gpu_venus_pci_initfn,
};
module_obj(TYPE_VIRTIO_GPU_VENUS_PCI);
module_kconfig(VIRTIO_PCI);
#endif

static void virtio_gpu_gl_pci_register_types(void)
{
    virtio_pci_types_register_insecure(&virtio_gpu_gl_pci_info);
#if VIRGL_VERSION_MAJOR >= 1
    virtio_pci_types_register_insecure(&virtio_gpu_venus_pci_info);
#endif
}

type_init(virtio_gpu_gl_pci_register_types)

module_dep("hw-display-virtio-gpu-pci");
