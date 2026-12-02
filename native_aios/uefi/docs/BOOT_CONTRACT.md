# UEFI Boot Contract (Design)

## Required execution sequence

1. Enter through the x86_64 UEFI application ABI with a valid image handle and
   system table; validate the firmware table signature and revision.
2. Initialize console output and discover GOP. Record framebuffer base, size,
   pixel format and stride; do not assume a fixed resolution or pixel layout.
3. Query the UEFI memory-map buffer size, allocate slack, retrieve the map and
   retain the map key and descriptor version.
4. Locate ACPI 2.0 configuration-table GUID first, then ACPI 1.0 fallback;
   validate the RSDP signature and checksum before passing the address onward.
5. Open the configured kernel image from the EFI System Partition, validate
   its format, architecture, bounds and digest, then load only into reserved
   memory described by the validated memory map.
6. Prepare a versioned boot-information structure containing memory map,
   framebuffer, ACPI RSDP and kernel image ranges.
7. Immediately before handoff, reacquire the final memory map and call
   ExitBootServices with that exact map key. On EFI_INVALID_PARAMETER, retry
   by reacquiring the map; do not call boot services after successful exit.
8. Transfer control to the documented x86_64 kernel entry ABI.

## Implementation boundary

The UEFI application is not implemented yet. Use the official UEFI specification
and a maintained Rust UEFI crate for protocol definitions and boot-services
calls; do not hand-roll firmware table layouts in production code. Pin the
crate version and target in a lockfile before adding a buildable EFI binary.

## Kernel handoff contract

The kernel entry must accept only a validated, versioned boot-information
structure. Early serial output, GDT/IDT installation, exception stubs, physical
frame allocator initialization, higher-half page tables and scheduler activation
must occur in documented order. Interrupts remain disabled until IDT and
interrupt-controller readiness are established.

## Safety

All testing must use QEMU + OVMF in an isolated D-drive build directory. Never
change host BCD, EFI partitions, Secure Boot settings or firmware boot order.
