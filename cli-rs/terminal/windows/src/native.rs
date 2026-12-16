use super::{Times, busiest};
use windows::{
    Win32::{
        Foundation::FILETIME,
        Graphics::Dxgi::{CreateDXGIFactory, IDXGIFactory},
        System::{
            Performance::{
                PDH_FMT_COUNTERVALUE_ITEM_W as Item, PDH_FMT_DOUBLE, PDH_HCOUNTER, PDH_HQUERY,
                PDH_MORE_DATA, PdhAddEnglishCounterW, PdhCloseQuery, PdhCollectQueryData,
                PdhGetFormattedCounterArrayW, PdhOpenQueryW,
            },
            SystemInformation::{GlobalMemoryStatusEx, MEMORYSTATUSEX},
            Threading::GetSystemTimes,
        },
    },
    core::{PCWSTR, w},
};

/// A missing counter is distinct from a measured zero. Memory pairs are used and total bytes.
pub struct Sample {
    pub cpu: Option<u64>,
    pub ram: Option<(u64, u64)>,
    pub gpu: Option<u64>,
    pub vram: Option<(u64, u64)>,
}

pub struct Counters {
    previous: Option<Times>,
    graphics: Option<Graphics>,
}

impl Default for Counters {
    fn default() -> Self {
        Self {
            previous: None,
            graphics: Graphics::open(),
        }
    }
}

impl Counters {
    pub fn read(&mut self) -> Sample {
        let previous = self.previous;
        self.previous = times();
        let cpu = self
            .previous
            .zip(previous)
            .and_then(|(now, old)| now.utilization(old));
        let mut data = Sample {
            cpu,
            ram: physical(),
            gpu: None,
            vram: None,
        };
        if let Some(query) = &mut self.graphics {
            query.sample(&mut data);
        }
        data
    }
}

fn times() -> Option<Times> {
    fn ticks(v: FILETIME) -> u64 {
        (u64::from(v.dwHighDateTime) << 32) | u64::from(v.dwLowDateTime)
    }
    let (mut idle, mut kernel, mut user) = Default::default();
    // SAFETY: the three separate output structures live for the entire call.
    unsafe { GetSystemTimes(Some(&mut idle), Some(&mut kernel), Some(&mut user)) }.ok()?;
    Some(Times {
        idle: ticks(idle),
        kernel: ticks(kernel),
        user: ticks(user),
    })
}

fn physical() -> Option<(u64, u64)> {
    let mut memory = MEMORYSTATUSEX {
        dwLength: size_of::<MEMORYSTATUSEX>() as u32,
        ..Default::default()
    };
    // SAFETY: the size matches the writable output buffer.
    unsafe { GlobalMemoryStatusEx(&mut memory) }.ok()?;
    Some((
        memory.ullTotalPhys.checked_sub(memory.ullAvailPhys)?,
        memory.ullTotalPhys,
    ))
}

fn adapter() -> Option<(String, u64)> {
    // SAFETY: windows-rs requests the interface by its IID and owns each returned reference.
    let factory: IDXGIFactory = unsafe { CreateDXGIFactory() }.ok()?;
    let mut best = None;
    for index in 0..32 {
        // SAFETY: the factory lives throughout enumeration. An absent adapter ends the list.
        let Ok(device) = (unsafe { factory.EnumAdapters(index) }) else {
            break;
        };
        // SAFETY: the device is live and the binding owns the output descriptor.
        let Ok(desc) = (unsafe { device.GetDesc() }) else {
            continue;
        };
        let bytes = desc.DedicatedVideoMemory as u64;
        if bytes > best.as_ref().map_or(0, |(_, capacity)| *capacity) {
            let id = desc.AdapterLuid;
            best = Some((
                format!("luid_0x{:08x}_0x{:08x}", id.HighPart as u32, id.LowPart),
                bytes,
            ));
        }
    }
    best
}

struct Graphics {
    query: PDH_HQUERY,
    engine: Option<PDH_HCOUNTER>,
    memory: Option<PDH_HCOUNTER>,
    adapter: String,
    capacity: u64,
}

impl Graphics {
    fn open() -> Option<Self> {
        let mut query = PDH_HQUERY::default();
        // SAFETY: a null source selects local real-time data. The query has one owner.
        if unsafe { PdhOpenQueryW(PCWSTR::null(), 0, &mut query) } != 0 {
            return None;
        }
        let add = |name: PCWSTR| {
            let mut counter = PDH_HCOUNTER::default();
            // SAFETY: callers supply static terminated paths. The query owns the counter.
            let status = unsafe { PdhAddEnglishCounterW(query, name, 0, &mut counter) };
            (status == 0).then_some(counter)
        };
        let engine = add(w!(r"\GPU Engine(*)\Utilization Percentage"));
        let memory = add(w!(r"\GPU Adapter Memory(*)\Dedicated Usage"));
        let (adapter, capacity) = adapter().unwrap_or_default();
        let graphics = Self {
            query,
            engine,
            memory,
            adapter,
            capacity,
        };
        (engine.is_some() || memory.is_some()).then_some(graphics)
    }

    fn sample(&mut self, data: &mut Sample) {
        // SAFETY: the live query and its counters belong exclusively to this sampler.
        if unsafe { PdhCollectQueryData(self.query) } != 0 {
            return;
        }
        if let Some(counter) = self.engine {
            data.gpu = busiest(&values(counter), &self.adapter);
        }
        if let Some(counter) = self.memory
            && self.capacity > 0
        {
            let name = format!("{}_phys_0", self.adapter);
            data.vram = values(counter)
                .into_iter()
                .find(|(key, used)| key == &name && (0.0..=self.capacity as f64).contains(used))
                .map(|(_, used)| (used.round() as u64, self.capacity));
        }
    }
}

impl Drop for Graphics {
    fn drop(&mut self) {
        // SAFETY: closing the owned query releases both counters exactly once.
        unsafe { PdhCloseQuery(self.query) };
    }
}

fn values(counter: PDH_HCOUNTER) -> Vec<(String, f64)> {
    let (mut size, mut count) = (0, 0);
    // SAFETY: a zero-sized query with no buffer requests the required byte count.
    let status = unsafe {
        PdhGetFormattedCounterArrayW(counter, PDH_FMT_DOUBLE, &mut size, &mut count, None)
    };
    if status != PDH_MORE_DATA || !(1..=16 * 1024 * 1024).contains(&size) {
        return Vec::new();
    }
    let mut buffer = vec![Item::default(); (size as usize).div_ceil(size_of::<Item>())];
    // SAFETY: aligned storage spans at least size bytes including names. On resize or failure,
    // discard this sample and let the next reading size its own buffer.
    let status = unsafe {
        PdhGetFormattedCounterArrayW(
            counter,
            PDH_FMT_DOUBLE,
            &mut size,
            &mut count,
            Some(buffer.as_mut_ptr()),
        )
    };
    if status != 0 || count as usize > buffer.len() {
        return Vec::new();
    }
    buffer[..count as usize]
        .iter()
        .filter_map(|item| {
            if item.FmtValue.CStatus > 1 || item.szName.is_null() {
                return None;
            }
            // SAFETY: successful PDH_FMT_DOUBLE records contain a double and a terminated name
            // backed by buffer, which is retained until all names have been copied.
            let value = unsafe { item.FmtValue.Anonymous.doubleValue };
            let name = unsafe { item.szName.to_string() }.ok()?;
            value
                .is_finite()
                .then(|| (name.to_ascii_lowercase(), value))
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn native_reading_starts_without_cpu_and_has_physical_memory() {
        let mut counters = Counters::default();
        let first = counters.read();
        assert!(first.cpu.is_none());
        assert!(
            first
                .ram
                .is_some_and(|(used, total)| total > 0 && used <= total)
        );
        let next = counters.read();
        assert!(next.cpu.is_none_or(|pct| pct <= 100));
        assert!(next.gpu.is_none_or(|pct| pct <= 100));
        assert!(next.vram.is_none_or(|(used, total)| used <= total));
    }
}
