//! Charts as drawings, from the JSON that the web chat draws charts from too.
//!
//! The text is a model's: a chart with a field, a kind or a size that is not known here is shown as the
//! code it is. Below each drawing stands a table with every value, as colours alone tell too little.

use std::fmt::Write as _;

use serde::Deserialize;

use crate::html::{Html, cut, escaped};

/// As many as there are colours that stay apart for everybody.
const MOST_SERIES: usize = 6;
const MOST_POINTS: usize = 48;
const LONGEST_NAME: usize = 120;
/// Beyond it a drawing's coordinates would say nothing.
const LARGEST: f64 = 1e15;
const WIDTH: f64 = 640.0;
const LEFT: f64 = 60.0;
const RIGHT: f64 = 16.0;
const TOP: f64 = 22.0;
const HEIGHT: f64 = 240.0;
const THICKEST: f64 = 24.0;
/// The width of a letter of the drawing, roughly.
const LETTER: f64 = 6.6;

#[derive(Clone, Copy, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
enum Shape {
    Bar,
    Hbar,
    Line,
    Area,
    Donut,
    Scatter,
}

#[derive(Default, Deserialize)]
#[serde(rename_all = "lowercase")]
enum Side {
    Prefix,
    #[default]
    Suffix,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Chart {
    #[serde(rename = "type")]
    shape: Shape,
    #[serde(default)]
    title: String,
    #[serde(default)]
    subtitle: String,
    #[serde(default)]
    unit: String,
    #[serde(default, rename = "unitPosition")]
    side: Option<Side>,
    #[serde(default, rename = "xLabel")]
    across: String,
    #[serde(default, rename = "yLabel")]
    up: String,
    #[serde(default)]
    labels: Vec<String>,
    #[serde(default)]
    series: Vec<Series>,
    /// Of a scatter chart with a single series.
    #[serde(default)]
    points: Vec<Point>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Series {
    #[serde(default)]
    name: String,
    #[serde(default)]
    values: Vec<Option<f64>>,
    #[serde(default)]
    points: Vec<Point>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Point {
    x: f64,
    y: f64,
    #[serde(default)]
    label: String,
}

impl Chart {
    /// None when `code` is no chart that can be drawn whole.
    pub fn read(code: &str) -> Option<Self> {
        let mut chart: Self = serde_json::from_str(code).ok()?;
        if !chart.points.is_empty() {
            let points = std::mem::take(&mut chart.points);
            chart.series.push(Series {
                name: String::new(),
                values: Vec::new(),
                points,
            });
        }
        chart.can_be_drawn().then_some(chart)
    }

    fn can_be_drawn(&self) -> bool {
        let names = [
            &self.title,
            &self.subtitle,
            &self.unit,
            &self.across,
            &self.up,
        ];
        let names = names.into_iter().chain(&self.labels);
        let names = names.chain(self.series.iter().map(|one| &one.name));
        let points = self.series.iter().flat_map(|one| &one.points);
        let mut names = names.chain(points.clone().map(|point| &point.label));
        if names.any(|name| name.chars().count() > LONGEST_NAME)
            || !(1..=MOST_SERIES).contains(&self.series.len())
        {
            return false;
        }
        let drawable = |value: f64| value.abs() <= LARGEST;
        if self.shape == Shape::Scatter {
            return self.labels.is_empty()
                && points
                    .into_iter()
                    .all(|at| drawable(at.x) && drawable(at.y))
                && self.series.iter().all(|one| {
                    one.values.is_empty() && (1..=MOST_POINTS).contains(&one.points.len())
                });
        }
        let values = || self.series.iter().flat_map(|one| &one.values).flatten();
        let fits = (1..=MOST_POINTS).contains(&self.labels.len())
            && self
                .series
                .iter()
                .all(|one| one.points.is_empty() && one.values.len() == self.labels.len())
            && values().all(|&value| drawable(value))
            && values().next().is_some();
        let whole = || {
            self.series.len() == 1
                && self.labels.len() <= MOST_SERIES
                && self.series[0]
                    .values
                    .iter()
                    .all(|value| value.is_some_and(|value| value >= 0.0))
                && values().sum::<f64>() > 0.0
        };
        fits && (self.shape != Shape::Donut || whole())
    }

    pub fn draw(&self, html: &mut Html) {
        html.tag("<figure class=\"chart\">\n");
        // These two have no axis to write it at.
        let up = match self.shape {
            Shape::Hbar | Shape::Donut => &*self.up,
            _ => "",
        };
        let below = [&*self.subtitle, up];
        let below = below.iter().filter(|text| !text.is_empty());
        let below: Vec<&str> = below.copied().collect();
        if !self.title.is_empty() || !below.is_empty() {
            html.tag("<figcaption>");
            html.say(&self.title);
            if !below.is_empty() {
                html.tag("<small>");
                html.say(&below.join(" · "));
                html.tag("</small>");
            }
            html.tag("</figcaption>\n");
        }
        let label = if self.title.is_empty() {
            "Chart"
        } else {
            &self.title
        };
        let label = escaped(label);
        let (drawing, height) = match self.shape {
            Shape::Bar => self.columns(),
            Shape::Hbar => self.bars(),
            Shape::Line | Shape::Area => self.lines(),
            Shape::Donut => self.ring(),
            Shape::Scatter => self.dots(),
        };
        // The table says what the drawing shows, in an order that can be read aloud.
        html.tag(&format!(
            "<div class=\"plot\" tabindex=\"0\" role=\"region\" aria-label=\"{label}\"><svg viewBox=\"0 0 {WIDTH} {height}\" role=\"img\" aria-label=\"{label}\">{drawing}</svg></div>\n"
        ));
        self.legend(html);
        self.table(html, &label);
        html.tag("</figure>\n");
    }

    fn legend(&self, html: &mut Html) {
        if self.series.len() == 1 {
            return;
        }
        let names = self.series.iter().map(|one| &one.name);
        html.tag("<ul class=\"legend\">");
        for (at, name) in names.enumerate() {
            html.tag(&format!("<li class=\"s{at}\">"));
            html.say(name);
            html.tag("</li>");
        }
        html.tag("</ul>\n");
    }

    fn table(&self, html: &mut Html, label: &str) {
        html.tag(&format!(
            "<details><summary>Values</summary>\n<div class=\"scroll\" tabindex=\"0\" role=\"region\" aria-label=\"{label}\">\n<table aria-label=\"{label}\">\n<thead>\n  <tr>"
        ));
        let head = |html: &mut Html, name: &str| {
            html.tag("<th scope=\"col\">");
            html.say(name);
            html.tag("</th>");
        };
        let cell = |html: &mut Html, column: &str, value: &str| {
            html.tag(&format!("<td data-label=\"{}\">", escaped(column)));
            html.say(value);
            html.tag("</td>");
        };
        let row = |html: &mut Html, name: &str| {
            html.tag("  <tr><th scope=\"row\">");
            html.say(name);
            html.tag("</th>");
        };
        head(html, &self.across);
        if self.shape == Shape::Scatter {
            let up = if self.up.is_empty() { "y" } else { &self.up };
            head(html, up);
            let named = self.series.iter().any(|one| {
                !one.name.is_empty() || one.points.iter().any(|at| !at.label.is_empty())
            });
            if named {
                head(html, "");
            }
            html.tag("</tr>\n</thead>\n<tbody>\n");
            for one in &self.series {
                for at in &one.points {
                    row(html, &number(at.x));
                    cell(html, up, &self.with_unit(at.y));
                    if named {
                        let about = [&*one.name, &*at.label].join(" ");
                        cell(html, "", about.trim());
                    }
                    html.tag("</tr>\n");
                }
            }
        } else {
            let columns: Vec<&str> = self
                .series
                .iter()
                .map(|one| {
                    if one.name.is_empty() {
                        &*self.up
                    } else {
                        &*one.name
                    }
                })
                .collect();
            for column in &columns {
                head(html, column);
            }
            html.tag("</tr>\n</thead>\n<tbody>\n");
            for (at, label) in self.labels.iter().enumerate() {
                row(html, label);
                for (one, column) in self.series.iter().zip(&columns) {
                    let value =
                        one.values[at].map_or("–".to_owned(), |value| self.with_unit(value));
                    cell(html, column, &value);
                }
                html.tag("</tr>\n");
            }
        }
        html.tag("</tbody>\n</table></div></details>\n");
    }

    fn with_unit(&self, value: f64) -> String {
        let number = number(value);
        let unit = self.unit.trim();
        let currency = matches!(
            unit.chars().next(),
            Some('$' | '€' | '£' | '¥' | '₪' | '₹' | '₩')
        );
        let before = match self.side {
            Some(Side::Prefix) => true,
            Some(Side::Suffix) => false,
            None => currency && unit.chars().count() == 1,
        };
        match (unit, before) {
            ("", _) => number,
            (_, true) if value < 0.0 => format!("−{unit}{}", number.trim_start_matches('−')),
            (_, true) => format!("{unit}{number}"),
            ("%" | "°", false) => format!("{number}{unit}"),
            (_, false) => format!("{number}\u{a0}{unit}"),
        }
    }

    /// Values drawn from zero, or, where only their course counts, from near the lowest.
    fn scale(&self, from_zero: bool) -> Scale {
        let values = self.series.iter().flat_map(|one| {
            let points = one.points.iter().map(|at| at.y);
            one.values.iter().flatten().copied().chain(points)
        });
        Scale::over(values, from_zero)
    }

    fn columns(&self) -> (String, f64) {
        let scale = self.scale(true);
        let mut svg = String::new();
        let bottom = self.frame(&mut svg, &scale);
        let slot = (WIDTH - LEFT - RIGHT) / self.labels.len() as f64;
        let many = self.series.len() as f64;
        let thick = ((slot * 0.72 - 2.0 * (many - 1.0)) / many).clamp(1.5, THICKEST);
        let zero = scale.place(0.0, bottom, TOP);
        // Beside each other, values as long as the bars are apart would run together.
        let room = if self.series.len() == 1 {
            slot
        } else {
            thick + 2.0
        };
        let named = self.fit_in(room);
        for at in 0..self.labels.len() {
            let start = LEFT + slot * (at as f64 + 0.5) - (thick * many + 2.0 * (many - 1.0)) / 2.0;
            for (series, one) in self.series.iter().enumerate() {
                let Some(value) = one.values[at] else {
                    continue;
                };
                let x = start + series as f64 * (thick + 2.0);
                let end = scale.place(value, bottom, TOP);
                let bar = upright(x, zero, end, thick);
                let title = self.title_of(&self.labels[at], &one.name, value);
                let _ = write!(
                    svg,
                    "<path class=\"mark s{series}\" d=\"{bar}\">{title}</path>"
                );
                if named {
                    let y = if value < 0.0 { end + 14.0 } else { end - 5.0 };
                    words(
                        &mut svg,
                        x + thick / 2.0,
                        y,
                        "middle",
                        "value",
                        &self.with_unit(value),
                    );
                }
            }
        }
        axis(&mut svg, LEFT, zero, WIDTH - RIGHT, zero);
        self.names_across(&mut svg, bottom, slot, 0.5);
        (svg, self.end(bottom))
    }

    fn bars(&self) -> (String, f64) {
        let many = self.series.len() as f64;
        let thick = if self.series.len() == 1 { 20.0 } else { 14.0 };
        let slot = many * (thick + 2.0) + 14.0;
        let longest = self
            .labels
            .iter()
            .map(|label| label.chars().count())
            .max()
            .unwrap_or(0);
        let left = (longest.min(26) as f64 * LETTER + 14.0).max(40.0);
        let scale = self.scale(true);
        let values = self
            .series
            .iter()
            .flat_map(|one| one.values.iter().flatten());
        let widest = values
            .map(|&value| self.with_unit(value).chars().count())
            .max()
            .unwrap_or(0);
        let edge = (widest as f64 * LETTER + 10.0).min(160.0);
        let from = left + if scale.low < 0.0 { edge } else { 0.0 };
        let to = (WIDTH - edge).max(from + 80.0);
        let mut svg = String::new();
        let zero = scale.place(0.0, from, to);
        for (at, label) in self.labels.iter().enumerate() {
            let top = 8.0 + slot * at as f64;
            let middle = top + (slot - 14.0) / 2.0 + 4.0;
            words(&mut svg, left - 8.0, middle, "end", "", &cut(label, 26));
            for (series, one) in self.series.iter().enumerate() {
                let Some(value) = one.values[at] else {
                    continue;
                };
                let y = top + series as f64 * (thick + 2.0);
                let end = scale.place(value, from, to);
                let bar = lying(y, zero, end, thick);
                let title = self.title_of(label, &one.name, value);
                let _ = write!(
                    svg,
                    "<path class=\"mark s{series}\" d=\"{bar}\">{title}</path>"
                );
                let (x, anchor) = if value < 0.0 {
                    (end - 6.0, "end")
                } else {
                    (end + 6.0, "start")
                };
                words(
                    &mut svg,
                    x,
                    y + thick / 2.0 + 4.0,
                    anchor,
                    "value",
                    &self.with_unit(value),
                );
            }
        }
        let bottom = 8.0 + slot * self.labels.len() as f64 - 8.0;
        axis(&mut svg, zero, 4.0, zero, bottom);
        (svg, bottom + 6.0)
    }

    fn lines(&self) -> (String, f64) {
        let scale = self.scale(self.shape == Shape::Area);
        let mut svg = String::new();
        let bottom = self.frame(&mut svg, &scale);
        let slot = (WIDTH - LEFT - RIGHT) / self.labels.len() as f64;
        let floor = scale.place(0.0_f64.clamp(scale.low, scale.high), bottom, TOP);
        for (series, one) in self.series.iter().enumerate() {
            let places: Vec<_> = one
                .values
                .iter()
                .enumerate()
                .map(|(at, value)| {
                    value.map(|value| {
                        (
                            LEFT + slot * (at as f64 + 0.5),
                            scale.place(value, bottom, TOP),
                        )
                    })
                })
                .collect();
            // A missing value breaks the line: nothing is known there.
            for run in places.split(Option::is_none) {
                let run: Vec<_> = run.iter().flatten().collect();
                let (Some(first), Some(last)) = (run.first(), run.last()) else {
                    continue;
                };
                let mut path = String::new();
                for (at, (x, y)) in run.iter().enumerate() {
                    let _ = write!(path, "{}{x:.1} {y:.1}", if at == 0 { "M" } else { "L" });
                }
                if self.shape == Shape::Area {
                    let _ = write!(
                        svg,
                        "<path class=\"area s{series}\" d=\"{path}L{:.1} {floor:.1}L{:.1} {floor:.1}Z\"></path>",
                        last.0, first.0
                    );
                }
                let _ = write!(svg, "<path class=\"line s{series}\" d=\"{path}\"></path>");
            }
            for (at, place) in places.iter().enumerate() {
                let (Some((x, y)), Some(value)) = (place, one.values[at]) else {
                    continue;
                };
                let title = self.title_of(&self.labels[at], &one.name, value);
                let _ = write!(
                    svg,
                    "<circle class=\"dot s{series}\" cx=\"{x:.1}\" cy=\"{y:.1}\" r=\"4\">{title}</circle>"
                );
            }
            // The last value of a line alone: ends of several would lie on each other.
            if let (1, Some((Some((x, y)), Some(value)))) =
                (self.series.len(), places.last().zip(one.values.last()))
            {
                words(
                    &mut svg,
                    *x,
                    y - 10.0,
                    "middle",
                    "value",
                    &self.with_unit(*value),
                );
            }
        }
        self.names_across(&mut svg, bottom, slot, 0.5);
        (svg, self.end(bottom))
    }

    fn dots(&self) -> (String, f64) {
        let scale = self.scale(false);
        let across = Scale::over(
            self.series
                .iter()
                .flat_map(|one| one.points.iter().map(|at| at.x)),
            false,
        );
        let mut svg = String::new();
        let bottom = self.frame(&mut svg, &scale);
        for step in across.steps() {
            let x = across.place(step, LEFT + 10.0, WIDTH - RIGHT - 16.0);
            words(&mut svg, x, bottom + 18.0, "middle", "", &number(step));
        }
        for (series, one) in self.series.iter().enumerate() {
            for at in &one.points {
                let x = across.place(at.x, LEFT + 10.0, WIDTH - RIGHT - 16.0);
                let y = scale.place(at.y, bottom, TOP);
                let about = [&*at.label, &number(at.x)].join(" ");
                let title = self.title_of(about.trim(), &one.name, at.y);
                let _ = write!(
                    svg,
                    "<circle class=\"dot s{series}\" cx=\"{x:.1}\" cy=\"{y:.1}\" r=\"5\">{title}</circle>"
                );
            }
        }
        if !self.across.is_empty() {
            words(
                &mut svg,
                f64::midpoint(LEFT, WIDTH),
                bottom + 36.0,
                "middle",
                "",
                &self.across,
            );
        }
        (svg, self.end(bottom))
    }

    fn ring(&self) -> (String, f64) {
        const MIDDLE: f64 = 110.0;
        const RADIUS: f64 = 80.0;
        let around = std::f64::consts::TAU * RADIUS;
        let values: Vec<f64> = self.series[0].values.iter().flatten().copied().collect();
        let all: f64 = values.iter().sum();
        let mut svg = String::new();
        let mut done = 0.0;
        let parts = values.iter().filter(|&&value| value > 0.0).count();
        let gap = if parts > 1 { 2.0 } else { 0.0 };
        for (at, value) in values.iter().enumerate() {
            let part = value / all;
            let length = (part * around - gap).max(0.0);
            let title = self.title_of(&self.labels[at], "", *value);
            if *value > 0.0 {
                let _ = write!(
                    svg,
                    "<circle class=\"slice s{at}\" cx=\"{MIDDLE}\" cy=\"{MIDDLE}\" r=\"{RADIUS}\" \
                     stroke-dasharray=\"{length:.2} {:.2}\" transform=\"rotate({:.2} {MIDDLE} {MIDDLE})\">{title}</circle>",
                    around - length,
                    done * 360.0 - 90.0
                );
            }
            done += part;
            let y = 40.0 + 26.0 * at as f64;
            let _ = write!(
                svg,
                "<rect class=\"mark s{at}\" x=\"250\" y=\"{:.1}\" width=\"10\" height=\"10\" rx=\"2\"></rect>",
                y - 9.0
            );
            words(&mut svg, 268.0, y, "start", "", &cut(&self.labels[at], 30));
            let said = format!("{} · {:.0}%", self.with_unit(*value), part * 100.0);
            words(&mut svg, WIDTH - RIGHT, y, "end", "value", &said);
        }
        (svg, 2.0 * MIDDLE)
    }

    /// The lines behind a chart, with their numbers and what they count. Returns where it stands.
    fn frame(&self, svg: &mut String, scale: &Scale) -> f64 {
        let bottom = HEIGHT;
        for step in scale.steps() {
            let y = scale.place(step, bottom, TOP);
            let right = WIDTH - RIGHT;
            let _ = write!(
                svg,
                "<line class=\"grid\" x1=\"{LEFT}\" y1=\"{y:.1}\" x2=\"{right}\" y2=\"{y:.1}\"></line>"
            );
            words(svg, LEFT - 8.0, y + 4.0, "end", "", &short(step));
        }
        let counted = if self.up.is_empty() {
            &self.unit
        } else {
            &self.up
        };
        if !counted.is_empty() {
            words(svg, 4.0, 10.0, "start", "", counted);
        }
        bottom
    }

    /// The names below a chart: as many as fit beside each other, each whole in the table.
    fn names_across(&self, svg: &mut String, bottom: f64, slot: f64, middle: f64) {
        let longest = self
            .labels
            .iter()
            .map(|label| label.chars().count())
            .max()
            .unwrap_or(0);
        let wanted = (longest.min(14) as f64 * LETTER + 8.0).max(slot.min(20.0));
        let every = (wanted / slot).ceil().max(1.0) as usize;
        let letters = ((slot * every as f64 - 6.0) / LETTER).floor().max(3.0) as usize;
        for (at, label) in self.labels.iter().enumerate().step_by(every) {
            let x = LEFT + slot * (at as f64 + middle);
            words(svg, x, bottom + 18.0, "middle", "", &cut(label, letters));
        }
        if !self.across.is_empty() {
            words(
                svg,
                f64::midpoint(LEFT, WIDTH),
                bottom + 36.0,
                "middle",
                "",
                &self.across,
            );
        }
    }

    fn end(&self, bottom: f64) -> f64 {
        bottom + if self.across.is_empty() { 26.0 } else { 44.0 }
    }

    fn fit_in(&self, room: f64) -> bool {
        let values = self
            .series
            .iter()
            .flat_map(|one| one.values.iter().flatten());
        let longest = values
            .map(|&value| self.with_unit(value).chars().count())
            .max()
            .unwrap_or(0);
        longest as f64 * LETTER + 4.0 <= room
    }

    /// What a mark says when the pointer rests on it.
    fn title_of(&self, label: &str, series: &str, value: f64) -> String {
        let name = [label, series]
            .iter()
            .filter(|word| !word.is_empty())
            .copied()
            .collect::<Vec<_>>();
        let said = format!("{}: {}", name.join(", "), self.with_unit(value));
        format!("<title>{}</title>", escaped(&said))
    }
}

struct Scale {
    low: f64,
    high: f64,
    step: f64,
}

impl Scale {
    fn over(values: impl Iterator<Item = f64>, from_zero: bool) -> Self {
        let start = if from_zero {
            (0.0, 0.0)
        } else {
            (f64::INFINITY, f64::NEG_INFINITY)
        };
        let (mut low, mut high) = values.fold(start, |(low, high), value| {
            (low.min(value), high.max(value))
        });
        if low >= high {
            // One value alone: some room around it.
            let room = if high == 0.0 { 1.0 } else { high.abs() * 0.1 };
            (low, high) = if from_zero {
                (low, low + 1.0)
            } else {
                (low - room, high + room)
            };
        }
        let rough = (high - low) / 4.0;
        let size = 10_f64.powf(rough.log10().floor());
        let step = [1.0, 2.0, 5.0, 10.0]
            .iter()
            .map(|times| times * size)
            .find(|&step| step >= rough * 0.999);
        let step = step.unwrap_or(10.0 * size);
        Self {
            low: (low / step).floor() * step,
            high: (high / step).ceil() * step,
            step,
        }
    }

    fn place(&self, value: f64, from: f64, to: f64) -> f64 {
        from + (value - self.low) / (self.high - self.low) * (to - from)
    }

    fn steps(&self) -> impl Iterator<Item = f64> {
        let (low, step) = (self.low, self.step);
        let many = ((self.high - low) / step).round().clamp(1.0, 12.0) as u32;
        (0..=many).map(move |at| {
            let value = low + step * f64::from(at);
            if value.abs() < step * 1e-6 {
                0.0
            } else {
                value
            }
        })
    }
}

fn axis(svg: &mut String, x1: f64, y1: f64, x2: f64, y2: f64) {
    let _ = write!(
        svg,
        "<line class=\"axis\" x1=\"{x1:.1}\" y1=\"{y1:.1}\" x2=\"{x2:.1}\" y2=\"{y2:.1}\"></line>"
    );
}

fn words(svg: &mut String, x: f64, y: f64, anchor: &str, class: &str, text: &str) {
    let class = if class.is_empty() {
        String::new()
    } else {
        format!(" class=\"{class}\"")
    };
    let text = escaped(text);
    let _ = write!(
        svg,
        "<text x=\"{x:.1}\" y=\"{y:.1}\" text-anchor=\"{anchor}\"{class}>{text}</text>"
    );
}

/// A bar that stands on `zero`, round at its end.
fn upright(x: f64, zero: f64, end: f64, thick: f64) -> String {
    let round = 4.0_f64.min(thick / 2.0).min((zero - end).abs());
    let turn = if end <= zero { round } else { -round };
    let (right, inner) = (x + thick, end + turn);
    format!(
        "M{x:.1} {zero:.1}V{inner:.1}Q{x:.1} {end:.1} {:.1} {end:.1}H{:.1}Q{right:.1} {end:.1} {right:.1} {inner:.1}V{zero:.1}Z",
        x + round,
        right - round
    )
}

/// The same bar lying on its side.
fn lying(y: f64, zero: f64, end: f64, thick: f64) -> String {
    let round = 4.0_f64.min((end - zero).abs());
    let turn = if end >= zero { -round } else { round };
    let (low, inner) = (y + thick, end + turn);
    format!(
        "M{zero:.1} {y:.1}H{inner:.1}Q{end:.1} {y:.1} {end:.1} {:.1}V{:.1}Q{end:.1} {low:.1} {inner:.1} {low:.1}H{zero:.1}Z",
        y + round,
        low - round
    )
}

/// A number whole, with commas between its thousands: 12,345.67.
fn number(value: f64) -> String {
    let said = format!("{}", value.abs());
    let (whole, part) = said
        .split_once('.')
        .map_or((&*said, ""), |(whole, part)| (whole, part));
    let mut text = String::new();
    if value < 0.0 {
        text.push('−');
    }
    for (at, digit) in whole.chars().enumerate() {
        if at > 0 && (whole.len() - at).is_multiple_of(3) {
            text.push(',');
        }
        text.push(digit);
    }
    if !part.is_empty() {
        text.push('.');
        text.push_str(part);
    }
    text
}

/// A number of an axis: 12K, 3.5M.
fn short(value: f64) -> String {
    let (size, letter) = match value.abs() {
        1e12.. => (1e12, "T"),
        1e9.. => (1e9, "B"),
        1e6.. => (1e6, "M"),
        1e4.. => (1e3, "K"),
        _ => (1.0, ""),
    };
    number((value / size * 1e6).round() / 1e6) + letter
}
