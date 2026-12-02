#![no_std]
//! Architecture-neutral kernel contracts; hardware activation is intentionally absent.

use niblit_aios_runtime::RuntimeAllocator;

pub const MAX_TASKS: usize = 64;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct PhysicalFrame {
    pub start: u64,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct MemoryRegion {
    pub start: u64,
    pub length: u64,
    pub kind: u32,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum ExceptionVector {
    DivideByZero = 0,
    Debug = 1,
    InvalidOpcode = 6,
    DoubleFault = 8,
    GeneralProtection = 13,
    PageFault = 14,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum TaskState {
    Empty,
    Ready,
    Running,
    Blocked,
}

pub trait PhysicalFrameAllocator {
    type Error;
    fn allocate_frame(&mut self) -> Result<PhysicalFrame, Self::Error>;
    fn release_frame(&mut self, frame: PhysicalFrame);
}

pub trait AddressSpace {
    type Error;
    fn map_page(&mut self, virtual_address: u64, frame: PhysicalFrame, flags: u64)
        -> Result<(), Self::Error>;
}

pub struct Scheduler {
    states: [TaskState; MAX_TASKS],
    cursor: usize,
}

impl Scheduler {
    pub const fn new() -> Self {
        Self { states: [TaskState::Empty; MAX_TASKS], cursor: 0 }
    }

    pub fn register_ready(&mut self) -> Option<usize> {
        let slot = self.states.iter().position(|state| *state == TaskState::Empty)?;
        self.states[slot] = TaskState::Ready;
        Some(slot)
    }

    pub fn next_ready(&mut self) -> Option<usize> {
        for offset in 0..MAX_TASKS {
            let slot = (self.cursor + offset) % MAX_TASKS;
            if self.states[slot] == TaskState::Ready {
                self.states[slot] = TaskState::Running;
                self.cursor = (slot + 1) % MAX_TASKS;
                return Some(slot);
            }
        }
        None
    }

    pub fn state(&self, slot: usize) -> Option<TaskState> {
        self.states.get(slot).copied()
    }
}

pub fn allocator_contract<A: RuntimeAllocator>(_allocator: &mut A) {}


#[cfg(test)]
mod tests {
    use super::{Scheduler, TaskState};

    #[test]
    fn scheduler_registers_and_selects_ready_tasks_round_robin() {
        let mut scheduler = Scheduler::new();
        let first = scheduler.register_ready().expect("first task slot");
        let second = scheduler.register_ready().expect("second task slot");

        assert_eq!(scheduler.next_ready(), Some(first));
        assert_eq!(scheduler.state(first), Some(TaskState::Running));
        assert_eq!(scheduler.next_ready(), Some(second));
        assert_eq!(scheduler.next_ready(), None);
    }

    #[test]
    fn scheduler_rejects_tasks_beyond_fixed_capacity() {
        let mut scheduler = Scheduler::new();
        for _ in 0..super::MAX_TASKS {
            assert!(scheduler.register_ready().is_some());
        }
        assert!(scheduler.register_ready().is_none());
    }
}
