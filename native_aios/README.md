# Niblit AIOS Native Boot & Kernel Scaffold

This directory is an isolated, freestanding development boundary. It does not
modify Windows boot configuration, EFI System Partitions, BCD, firmware, or
the running Niblit services.

## Workspace

- `aios_runtime/`: allocation-free tensor, telemetry and allocator contracts.
- `kernel/`: allocation-free memory, paging and scheduler contracts.
- `uefi/`: boot handoff design and implementation requirements.

## Current maturity

The Rust crates are compile-checkable host-side contracts, not a bootable OS.
There is no UEFI executable, kernel image, linker script, bootable disk image,
or QEMU launch target yet. Do not flash, install, or chainload these files.

## Build boundary

Run from this directory:

```powershell
cargo check --workspace --locked
```

The workspace intentionally has no third-party dependencies at this stage.
Cross-target UEFI builds are blocked until the UEFI target, UEFI protocol
implementation, linker configuration, OVMF firmware and QEMU are available.
