// SPDX-FileCopyrightText: 2013-2022 Cole Bemis, as part of Feather
// SPDX-FileCopyrightText: 2022 Lucide Contributors
// SPDX-License-Identifier: ISC

//! The drawings of the page, from Lucide (ISC), as `<svg>` elements.

/// One drawing: its class and its shapes.
#[derive(Clone, Copy)]
pub struct Icon(&'static str, &'static str);

impl Icon {
    /// The element, `size` pixels wide and high. It says nothing to a screen reader.
    pub fn drawn(self, size: u8) -> String {
        let Self(class, shapes) = self;
        format!(
            "<svg width=\"{size}\" height=\"{size}\" viewBox=\"0 0 24 24\" fill=\"none\" \
             stroke=\"currentColor\" stroke-width=\"1.75\" stroke-linecap=\"round\" \
             stroke-linejoin=\"round\" class=\"{class}\" aria-hidden=\"true\">{shapes}</svg>"
        )
    }
}

pub const BOOK: Icon = Icon(
    "lucide lucide-book-open",
    r#"<path d="M12 7v14"></path><path d="M3 18a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h5a4 4 0 0 1 4 4 4 4 0 0 1 4-4h5a1 1 0 0 1 1 1v13a1 1 0 0 1-1 1h-6a3 3 0 0 0-3 3 3 3 0 0 0-3-3z"></path>"#,
);
pub const MOON: Icon = Icon(
    "lucide lucide-moon",
    r#"<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"></path>"#,
);
pub const SUN: Icon = Icon(
    "lucide lucide-sun",
    r#"<circle cx="12" cy="12" r="4"></circle><path d="M12 2v2"></path><path d="M12 20v2"></path><path d="m4.93 4.93 1.41 1.41"></path><path d="m17.66 17.66 1.41 1.41"></path><path d="M2 12h2"></path><path d="M20 12h2"></path><path d="m6.34 17.66-1.41 1.41"></path><path d="m19.07 4.93-1.41 1.41"></path>"#,
);
pub const MENU: Icon = Icon(
    "lucide lucide-list",
    r#"<path d="M3 12h.01"></path><path d="M3 18h.01"></path><path d="M3 6h.01"></path><path d="M8 12h13"></path><path d="M8 18h13"></path><path d="M8 6h13"></path>"#,
);
pub const CLOSE: Icon = Icon(
    "lucide lucide-x",
    r#"<path d="M18 6 6 18"></path><path d="m6 6 12 12"></path>"#,
);
pub const CHECK: Icon = Icon(
    "lucide lucide-circle-check",
    r#"<circle cx="12" cy="12" r="10"></circle><path d="m9 12 2 2 4-4"></path>"#,
);
pub const CODE: Icon = Icon(
    "lucide lucide-code-xml lucide-code-2",
    r#"<path d="m18 16 4-4-4-4"></path><path d="m6 8-4 4 4 4"></path><path d="m14.5 4-5 16"></path>"#,
);
pub const SELECT: Icon = Icon(
    "lucide lucide-scan-text",
    r#"<path d="M3 7V5a2 2 0 0 1 2-2h2"></path><path d="M17 3h2a2 2 0 0 1 2 2v2"></path><path d="M21 17v2a2 2 0 0 1-2 2h-2"></path><path d="M7 21H5a2 2 0 0 1-2-2v-2"></path><path d="M7 8h8"></path><path d="M7 12h10"></path><path d="M7 16h6"></path>"#,
);
pub const OPEN: Icon = Icon(
    "lucide lucide-chevron-down",
    r#"<path d="m6 9 6 6 6-6"></path>"#,
);

/// What a section may be marked with, by its name in `contracts/choices.json`.
pub fn section(name: &str) -> Option<Icon> {
    Some(match name {
        "summary" => Icon(
            "lucide lucide-file-text",
            r#"<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"></path><path d="M14 2v4a2 2 0 0 0 2 2h4"></path><path d="M10 9H8"></path><path d="M16 13H8"></path><path d="M16 17H8"></path>"#,
        ),
        "goal" => Icon(
            "lucide lucide-target",
            r#"<circle cx="12" cy="12" r="10"></circle><circle cx="12" cy="12" r="6"></circle><circle cx="12" cy="12" r="2"></circle>"#,
        ),
        "findings" => Icon(
            "lucide lucide-lightbulb",
            r#"<path d="M15 14c.2-1 .7-1.7 1.5-2.5 1-.9 1.5-2.2 1.5-3.5A6 6 0 0 0 6 8c0 1 .2 2.2 1.5 3.5.7.7 1.3 1.5 1.5 2.5"></path><path d="M9 18h6"></path><path d="M10 22h4"></path>"#,
        ),
        "comparison" => Icon(
            "lucide lucide-table-2",
            r#"<path d="M9 3H5a2 2 0 0 0-2 2v4m6-6h10a2 2 0 0 1 2 2v4M9 3v18m0 0h10a2 2 0 0 0 2-2V9M9 21H5a2 2 0 0 1-2-2V9m0 0h18"></path>"#,
        ),
        "design" => Icon(
            "lucide lucide-layers lucide-layers-3",
            r#"<path d="M12.83 2.18a2 2 0 0 0-1.66 0L2.6 6.08a1 1 0 0 0 0 1.83l8.58 3.91a2 2 0 0 0 1.66 0l8.58-3.9a1 1 0 0 0 0-1.83z"></path><path d="M2 12a1 1 0 0 0 .58.91l8.6 3.91a2 2 0 0 0 1.65 0l8.58-3.9A1 1 0 0 0 22 12"></path><path d="M2 17a1 1 0 0 0 .58.91l8.6 3.91a2 2 0 0 0 1.65 0l8.58-3.9A1 1 0 0 0 22 17"></path>"#,
        ),
        "steps" => Icon(
            "lucide lucide-list-checks",
            r#"<path d="m3 17 2 2 4-4"></path><path d="m3 7 2 2 4-4"></path><path d="M13 6h8"></path><path d="M13 12h8"></path><path d="M13 18h8"></path>"#,
        ),
        "phases" => Icon(
            "lucide lucide-list-tree",
            r#"<path d="M21 12h-8"></path><path d="M21 6H8"></path><path d="M21 18h-8"></path><path d="M3 6v4c0 1.1.9 2 2 2h3"></path><path d="M3 10v6c0 1.1.9 2 2 2h3"></path>"#,
        ),
        "files" => Icon(
            "lucide lucide-files",
            r#"<path d="M20 7h-3a2 2 0 0 1-2-2V2"></path><path d="M9 18a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h7l4 4v10a2 2 0 0 1-2 2Z"></path><path d="M3 7.6v12.8A1.6 1.6 0 0 0 4.6 22h9.8"></path>"#,
        ),
        "risks" => Icon(
            "lucide lucide-shield-exclamation-point lucide-shield-alert",
            r#"<path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z"></path><path d="M12 8v4"></path><path d="M12 16h.01"></path>"#,
        ),
        "checks" => Icon(
            "lucide lucide-clipboard-check",
            r#"<rect width="8" height="4" x="8" y="2" rx="1" ry="1"></rect><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"></path><path d="m9 14 2 2 4-4"></path>"#,
        ),
        "questions" => Icon(
            "lucide lucide-circle-help",
            r#"<circle cx="12" cy="12" r="10"></circle><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"></path><path d="M12 17h.01"></path>"#,
        ),
        "sources" => Icon(
            "lucide lucide-book-marked",
            r#"<path d="M10 2v8l3-3 3 3V2"></path><path d="M4 19.5v-15A2.5 2.5 0 0 1 6.5 2H19a1 1 0 0 1 1 1v18a1 1 0 0 1-1 1H6.5a1 1 0 0 1 0-5H20"></path>"#,
        ),
        _ => return None,
    })
}
