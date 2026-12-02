#![no_std]
//! Freestanding, allocation-free contracts shared by the Niblit AIOS kernel.

pub const TELEMETRY_DIGEST_BYTES: usize = 32;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct TensorDescriptor {
    pub element_count: u64,
    pub element_width_bytes: u8,
    pub rank: u8,
    pub dimensions: [u64; 8],
}

impl TensorDescriptor {
    pub const fn is_valid(&self) -> bool {
        self.element_count > 0
            && self.element_width_bytes > 0
            && self.rank > 0
            && self.rank as usize <= self.dimensions.len()
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct TelemetryRecord {
    pub event_code: u16,
    pub sequence: u64,
    pub monotonic_ticks: u64,
    pub payload_sha256: [u8; TELEMETRY_DIGEST_BYTES],
}

pub trait RuntimeAllocator {
    type Error;

    fn allocate(&mut self, size: usize, align: usize) -> Result<usize, Self::Error>;
    fn deallocate(&mut self, address: usize, size: usize, align: usize);
}


#[cfg(test)]
mod tests {
    use super::TensorDescriptor;

    #[test]
    fn tensor_descriptor_requires_rank_and_element_width() {
        let valid = TensorDescriptor {
            element_count: 4,
            element_width_bytes: 2,
            rank: 1,
            dimensions: [4, 0, 0, 0, 0, 0, 0, 0],
        };
        assert!(valid.is_valid());
        assert!(!TensorDescriptor { rank: 0, ..valid }.is_valid());
        assert!(!TensorDescriptor { element_width_bytes: 0, ..valid }.is_valid());
    }
}
