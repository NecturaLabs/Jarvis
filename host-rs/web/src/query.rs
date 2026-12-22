//! The fields of a query, read as Python's `parse_qs` reads them.

/// The fields that have a value, in order.
#[derive(Default)]
pub struct Query(Vec<(String, String)>);

impl Query {
    /// `None` when there are more than `most` fields, with a value or without.
    pub fn read(query: &str, most: usize) -> Option<Self> {
        if query.split('&').count() > most {
            return None;
        }
        // One field at a time: a part without "=" is none.
        let fields = query.split('&').filter(|field| field.contains('='));
        let read = fields.flat_map(|field| form_urlencoded::parse(field.as_bytes()));
        Some(Self(
            read.filter(|(_, value)| !value.is_empty())
                .map(|(name, value)| (name.into_owned(), value.into_owned()))
                .collect(),
        ))
    }

    pub fn first(&self, name: &str) -> Option<&str> {
        self.0
            .iter()
            .find(|(found, _)| found == name)
            .map(|(_, value)| value.as_str())
    }

    /// The value of a field that is there once.
    pub fn only(&self, name: &str) -> Option<&str> {
        let value = self.first(name)?;
        (self.0.iter().filter(|(found, _)| found == name).count() == 1).then_some(value)
    }

    pub fn has(&self, name: &str) -> bool {
        self.first(name).is_some()
    }

    /// Whether a field is there once, with this value.
    pub fn is(&self, name: &str, value: &str) -> bool {
        self.only(name) == Some(value)
    }
}
