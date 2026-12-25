//! Where the nodes and links of a flowchart go, and its drawing.
//!
//! `along` runs the way of the flow and `beside` across it, so that one layout serves every direction.
//! Nodes stand in rows by how far they are from the start. A link that runs back, or would cross a
//! node, goes around the drawing in a lane of its own.

use std::fmt::Write as _;

use super::{
    Drawing, LETTER, at,
    flow::{Flow, Node, Shape, Way},
    head,
    links::{End, Line, Link},
    rect, text,
};

const PAD: f64 = 16.0;
const WIDEST_LINE: usize = 24;
const MOST_LINES: usize = 7;
const LABEL_HEIGHT: f64 = 20.0;
const LONGEST_LABEL: usize = 30;
/// Around the nodes of a group, and above them for its title.
const MARGIN: f64 = 14.0;
const TITLE: f64 = 28.0;
/// Of a link from a node to itself.
const LOOP: f64 = 34.0;

#[derive(Clone, Copy)]
struct Spot {
    along: f64,
    beside: f64,
}

#[derive(Clone, Copy)]
struct Placed {
    row: usize,
    /// The nearest corner, and the size.
    start: Spot,
    size: Spot,
}

impl Placed {
    fn middle(&self) -> Spot {
        Spot {
            along: self.start.along + self.size.along / 2.0,
            beside: self.start.beside + self.size.beside / 2.0,
        }
    }
}

struct Label {
    text: String,
    width: f64,
}

struct Route {
    link: usize,
    path: String,
    points: Vec<(f64, f64)>,
    /// The way in which it leaves and arrives.
    leaves: (f64, f64),
    arrives: (f64, f64),
    label: Option<(f64, f64, Label)>,
}

struct Plan<'a> {
    flow: &'a Flow,
    is_across: bool,
    /// How many steps each node is from the start.
    depth: Vec<usize>,
    placed: Vec<Placed>,
    rows: Vec<(f64, f64)>,
    lines: Vec<Vec<String>>,
}

pub fn draw(flow: &Flow) -> Option<Drawing> {
    let lines: Vec<_> = flow.nodes.iter().map(|node| wrapped(&node.label)).collect();
    if lines.iter().any(|lines| lines.len() > MOST_LINES) {
        return None;
    }
    let plan = Plan::new(flow, lines)?;
    let groups = plan.groups()?;
    let routes = plan.routes(&groups);
    Some(plan.drawing(&groups, &routes))
}

/// A label in lines that fit a node. One long word is cut where the line ends.
fn wrapped(label: &str) -> Vec<String> {
    let mut lines = Vec::new();
    for part in label.split('\n') {
        let mut line = String::new();
        let mut long = 0;
        for word in part.split_whitespace() {
            let letters: Vec<char> = word.chars().collect();
            for piece in letters.chunks(WIDEST_LINE) {
                if long > 0 && long + 1 + piece.len() > WIDEST_LINE {
                    lines.push(std::mem::take(&mut line));
                    long = 0;
                }
                if long > 0 {
                    line.push(' ');
                    long += 1;
                }
                line.extend(piece);
                long += piece.len();
            }
        }
        lines.push(line);
    }
    lines
}

fn size(shape: Shape, lines: &[String]) -> (f64, f64) {
    let longest = lines.iter().map(|line| line.chars().count()).max();
    let width = (longest.unwrap_or(0) as f64 * LETTER + 28.0).max(84.0);
    let height = (lines.len() as f64 * 16.0 + 20.0).max(38.0);
    match shape {
        // Its words stand where it is widest.
        Shape::Diamond => ((width * 1.2 + 24.0).max(108.0), height * 1.4 + 16.0),
        Shape::Circle => {
            let across = width.max(height).max(56.0);
            (across, across)
        }
        Shape::Cylinder => (width, height + 14.0),
        Shape::Hexagon => (width + 20.0, height),
        _ => (width, height),
    }
}

fn label_of(link: &Link) -> Option<Label> {
    if link.label.is_empty() || link.line == Line::Hidden {
        return None;
    }
    let text = crate::html::cut(&link.label.replace('\n', " "), LONGEST_LABEL);
    let width = text.chars().count() as f64 * 6.8 + 16.0;
    Some(Label { text, width })
}

/// How far each node is from the start by its longest way there, leaving out links that run back.
fn depths(flow: &Flow) -> Vec<usize> {
    let count = flow.nodes.len();
    let mut after = vec![Vec::new(); count];
    for (from, to, _) in &flow.links {
        if from != to {
            after[*from].push(*to);
        }
    }
    // 0: not seen, 1: on the way, 2: done. Without recursion, as a chain may be long.
    let mut seen = vec![0; count];
    let mut order = Vec::new();
    let mut back = Vec::new();
    for start in 0..count {
        if seen[start] != 0 {
            continue;
        }
        seen[start] = 1;
        let mut way = vec![(start, 0)];
        while let Some((node, next)) = way.last_mut() {
            let node = *node;
            let Some(&to) = after[node].get(*next) else {
                seen[node] = 2;
                order.push(node);
                way.pop();
                continue;
            };
            *next += 1;
            match seen[to] {
                0 => {
                    seen[to] = 1;
                    way.push((to, 0));
                }
                1 => back.push((node, to)),
                _ => {}
            }
        }
    }
    let mut depth = vec![0; count];
    for &node in order.iter().rev() {
        for &to in &after[node] {
            if !back.contains(&(node, to)) {
                depth[to] = depth[to].max(depth[node] + 1);
            }
        }
    }
    depth
}

impl<'a> Plan<'a> {
    fn new(flow: &'a Flow, lines: Vec<Vec<String>>) -> Option<Self> {
        let is_across = matches!(flow.way, Way::Left | Way::Right);
        let depth = depths(flow);
        let last = depth.iter().copied().max()?;
        let turned = matches!(flow.way, Way::Up | Way::Left);
        let row_of = |node: usize| {
            if turned {
                last - depth[node]
            } else {
                depth[node]
            }
        };
        let count = flow.nodes.len();
        let sizes: Vec<Spot> = (flow.nodes.iter().zip(&lines))
            .map(|(node, lines)| {
                let (w, h) = size(node.shape, lines);
                let (along, beside) = if is_across { (w, h) } else { (h, w) };
                Spot { along, beside }
            })
            .collect();
        let mut rows: Vec<Vec<usize>> = vec![Vec::new(); last + 1];
        for node in 0..count {
            rows[row_of(node)].push(node);
        }
        sort(flow, &mut rows, &depth, turned);

        // What a loop and its label need: above a node when the flow goes across, else beside it.
        let loops: Vec<f64> = (0..count)
            .map(|node| {
                let mine = flow
                    .links
                    .iter()
                    .filter(|(a, b, _)| *a == node && *b == node);
                mine.map(|(.., link)| {
                    let label = label_of(link).map_or(0.0, |label| {
                        if is_across { LABEL_HEIGHT } else { label.width }
                    });
                    LOOP + label
                })
                .fold(0.0, f64::max)
            })
            .collect();
        let (between, apart) = if is_across {
            (68.0, 32.0)
        } else {
            (54.0, 36.0)
        };
        let mut gaps = vec![between; rows.len()];
        if is_across {
            for (from, to, link) in &flow.links {
                let (a, b) = (row_of(*from), row_of(*to));
                let room = match label_of(link) {
                    Some(label) if a.abs_diff(b) == 1 => label.width + 36.0,
                    _ => 0.0,
                };
                let gap = &mut gaps[a.min(b)];
                *gap = f64::max(*gap, room);
            }
        }
        let room = |node: usize| sizes[node].beside + loops[node];
        let wide = |nodes: &[usize]| {
            let gaps = nodes.len().saturating_sub(1) as f64 * apart;
            nodes.iter().map(|&node| room(node)).sum::<f64>() + gaps
        };

        let bands = bands(flow, &rows);
        let most = bands.iter().copied().max().unwrap_or(0) + 1;
        let in_band = |row: &[usize], band: usize| -> Vec<usize> {
            let mine = row.iter().copied();
            mine.filter(|&node| bands[node] == band).collect()
        };
        let widths: Vec<f64> = (0..most)
            .map(|band| {
                let rows = rows.iter().map(|row| wide(&in_band(row, band)));
                rows.fold(0.0, f64::max)
            })
            .collect();

        let mut placed = vec![
            Placed {
                row: 0,
                start: Spot {
                    along: 0.0,
                    beside: 0.0
                },
                size: Spot {
                    along: 0.0,
                    beside: 0.0
                },
            };
            count
        ];
        let mut spans = Vec::with_capacity(rows.len());
        let mut along = 0.0;
        for (row, nodes) in rows.iter().enumerate() {
            let high = nodes.iter().map(|&node| sizes[node].along);
            let high = high.fold(36.0, f64::max);
            let mut left = 0.0;
            for (band, width) in widths.iter().enumerate() {
                let mine = in_band(nodes, band);
                let mut beside = left + (width - wide(&mine)) / 2.0;
                for node in mine {
                    let size = sizes[node];
                    placed[node] = Placed {
                        row,
                        start: Spot {
                            along: along + (high - size.along) / 2.0,
                            beside: beside + if is_across { loops[node] } else { 0.0 },
                        },
                        size,
                    };
                    beside += room(node) + apart;
                }
                left += width + 56.0;
            }
            spans.push((along, along + high));
            along += high + gaps[row];
        }
        Some(Self {
            flow,
            is_across,
            depth,
            placed,
            rows: spans,
            lines,
        })
    }

    fn xy(&self, spot: Spot) -> (f64, f64) {
        if self.is_across {
            (spot.along, spot.beside)
        } else {
            (spot.beside, spot.along)
        }
    }

    /// A node's place on the drawing: its corner and size.
    fn corner(&self, node: usize) -> [f64; 4] {
        let Placed { start, size, .. } = self.placed[node];
        let ((x, y), (w, h)) = (self.xy(start), self.xy(size));
        [x, y, w, h]
    }

    /// The boxes of the groups that hold anything. None when one would also hold a stranger.
    fn groups(&self) -> Option<Vec<(usize, [f64; 4])>> {
        let groups = &self.flow.groups;
        let is_in = |mut group: Option<usize>, of: usize| {
            while let Some(at) = group {
                if at == of {
                    return true;
                }
                group = groups[at].inside;
            }
            false
        };
        // One around another needs more room, by how many lie within each other.
        let mut layers = vec![0_u8; groups.len()];
        for at in (0..groups.len()).rev() {
            if let Some(outer) = groups[at].inside {
                layers[outer] = layers[outer].max(layers[at] + 1);
            }
        }
        let mut boxes = Vec::new();
        for (at, layer) in layers.iter().enumerate() {
            let (members, others): (Vec<_>, Vec<_>) =
                (0..self.placed.len()).partition(|&node| is_in(self.flow.nodes[node].group, at));
            let Some(mut area) = around(members.iter().map(|&node| self.corner(node))) else {
                continue;
            };
            let more = f64::from(*layer);
            let (side, top) = (MARGIN + more * 10.0, TITLE + more * 24.0);
            let title = groups[at].title.chars().count() as f64 * 6.8 + 24.0;
            area = [
                area[0] - side,
                area[1] - top,
                (area[2] + side * 2.0).max(title),
                area[3] + top + side,
            ];
            if others.iter().any(|&node| overlap(area, self.corner(node))) {
                return None;
            }
            boxes.push((at, area));
        }
        let apart = boxes.iter().enumerate().all(|(at, (one, area))| {
            boxes[at + 1..].iter().all(|(other, second)| {
                is_in(Some(*other), *one) || is_in(Some(*one), *other) || !overlap(*area, *second)
            })
        });
        apart.then_some(boxes)
    }

    fn routes(&self, groups: &[(usize, [f64; 4])]) -> Vec<Route> {
        let mut routes = Vec::new();
        let mut around = Vec::new();
        let mut taken = Vec::new();
        for (link, (from, to, _)) in self.flow.links.iter().enumerate() {
            if from == to {
                routes.push(self.to_itself(link, *from));
                continue;
            }
            let runs_back = self.depth[*to] <= self.depth[*from];
            let is_second = taken.contains(&(*from, *to));
            match self.direct(link, *from, *to) {
                Some(route) if !runs_back && !is_second => {
                    taken.push((*from, *to));
                    routes.push(route);
                }
                _ => around.push(link),
            }
        }
        // The lanes begin where everything else ends.
        let far = |[x, y, w, h]: [f64; 4]| if self.is_across { y + h } else { x + w };
        let nodes = (0..self.placed.len()).map(|node| far(self.corner(node)));
        let boxes = groups.iter().map(|(_, area)| far(*area));
        let loops = routes.iter().filter_map(|route| {
            let (from, to, _) = &self.flow.links[route.link];
            let (x, _, label) = route.label.as_ref()?;
            (from == to && !self.is_across).then_some(x + label.width / 2.0)
        });
        let edge = nodes.chain(boxes).chain(loops).fold(0.0, f64::max);
        routes.extend(self.lanes(&around, edge));
        routes
    }

    /// From one node to the next in a single bend. None when a node is in its way.
    fn direct(&self, link: usize, from: usize, to: usize) -> Option<Route> {
        let (a, b) = (self.placed[from], self.placed[to]);
        let sign = if b.start.along >= a.start.along {
            1.0
        } else {
            -1.0
        };
        let side = |node: Placed, sign: f64| Spot {
            along: node.middle().along + sign * node.size.along / 2.0,
            beside: node.middle().beside,
        };
        let (start, end) = (side(a, sign), side(b, -sign));
        let bend = sign * (end.along - start.along).abs().mul_add(0.45, 0.0).max(22.0);
        let first = Spot {
            along: start.along + bend,
            ..start
        };
        let second = Spot {
            along: end.along - bend,
            ..end
        };
        let on = |t: f64| {
            let u = 1.0 - t;
            let mix = |p: f64, q: f64, r: f64, s: f64| {
                u * u * u * p + 3.0 * u * u * t * q + 3.0 * u * t * t * r + t * t * t * s
            };
            Spot {
                along: mix(start.along, first.along, second.along, end.along),
                beside: mix(start.beside, first.beside, second.beside, end.beside),
            }
        };
        let is_clear = (1..32).all(|step| {
            let spot = on(f64::from(step) / 32.0);
            self.placed.iter().enumerate().all(|(node, it)| {
                node == from
                    || node == to
                    || spot.along < it.start.along - 4.0
                    || spot.along > it.start.along + it.size.along + 4.0
                    || spot.beside < it.start.beside - 4.0
                    || spot.beside > it.start.beside + it.size.beside + 4.0
            })
        });
        if !is_clear {
            return None;
        }
        let [start, first, second, end] = [start, first, second, end].map(|spot| self.xy(spot));
        let way = self.xy(Spot {
            along: sign,
            beside: 0.0,
        });
        // Links that part from one node have their labels nearer to where they lead.
        let (x, y) = self.xy(on(0.58));
        Some(Route {
            link,
            path: format!(
                "M{},{} C{},{} {},{} {},{}",
                at(start.0),
                at(start.1),
                at(first.0),
                at(first.1),
                at(second.0),
                at(second.1),
                at(end.0),
                at(end.1)
            ),
            points: vec![start, end],
            leaves: way,
            arrives: way,
            label: label_of(&self.flow.links[link].2).map(|label| (x, y, label)),
        })
    }

    fn to_itself(&self, link: usize, node: usize) -> Route {
        let [x, y, w, h] = self.corner(node);
        let label = label_of(&self.flow.links[link].2);
        // Away from the side where the flow goes on.
        let (start, first, second, end, arrives) = if self.is_across {
            let (left, right) = (x + w * 0.35, x + w * 0.65);
            let top = y - LOOP;
            let (first, second) = ((left - 12.0, top), (right + 12.0, top));
            ((left, y), first, second, (right, y), (0.0, 1.0))
        } else {
            let (x, up, down) = (x + w, y + h * 0.35, y + h * 0.7);
            let (first, second) = ((x + LOOP, up - 12.0), (x + LOOP, down + 12.0));
            ((x, up), first, second, (x, down), (-1.0, 0.0))
        };
        let middle = ((first.0 + second.0) / 2.0, (first.1 + second.1) / 2.0);
        let label = label.map(|label| {
            if self.is_across {
                (middle.0, middle.1 - 2.0, label)
            } else {
                (middle.0 - 4.0 + label.width / 2.0, middle.1, label)
            }
        });
        Route {
            link,
            path: format!(
                "M{},{} C{},{} {},{} {},{}",
                at(start.0),
                at(start.1),
                at(first.0),
                at(first.1),
                at(second.0),
                at(second.1),
                at(end.0),
                at(end.1)
            ),
            points: vec![start, middle, end],
            leaves: (-arrives.0, -arrives.1),
            arrives,
            label,
        }
    }

    /// The links that go around, each in a lane of its own where they lie side by side.
    fn lanes(&self, links: &[usize], edge: f64) -> Vec<Route> {
        let ends = |link: usize| {
            let (from, to, _) = &self.flow.links[link];
            let (a, b) = (
                self.placed[*from].middle().along,
                self.placed[*to].middle().along,
            );
            (a.min(b), a.max(b))
        };
        let mut order = links.to_vec();
        order.sort_by(|a, b| {
            let long = |link: usize| ends(link).1 - ends(link).0;
            long(*a).total_cmp(&long(*b))
        });
        let mut lanes: Vec<Vec<usize>> = Vec::new();
        for link in order {
            let (low, high) = ends(link);
            let is_free = |lane: &Vec<usize>| {
                let taken = lane.iter().map(|other| ends(*other));
                taken
                    .into_iter()
                    .all(|(a, b)| high + 24.0 < a || low > b + 24.0)
            };
            match lanes.iter().position(is_free) {
                Some(lane) => lanes[lane].push(link),
                None => lanes.push(vec![link]),
            }
        }
        // Links that share a node leave it at places of their own.
        let mut used = vec![0_u32; self.placed.len()];
        let mut routes = Vec::new();
        let mut far = edge;
        for lane in &lanes {
            let labels = lane
                .iter()
                .filter_map(|&link| label_of(&self.flow.links[link].2));
            let half = labels.map(|label| {
                if self.is_across {
                    LABEL_HEIGHT
                } else {
                    label.width
                }
            });
            let half = half.fold(0.0, f64::max) / 2.0;
            let here = far + 18.0 + half;
            far = here + half;
            for &link in lane {
                routes.push(self.lane(link, here, &mut used));
            }
        }
        routes
    }

    fn lane(&self, link: usize, lane: f64, used: &mut [u32]) -> Route {
        let (from, to, what) = &self.flow.links[link];
        let mut leave = |node: usize, other: usize| {
            let it = self.placed[node];
            let middle = it.middle();
            let turn = used[node];
            used[node] += 1;
            // The middle first, then a little to each side of it.
            let sign = if turn.is_multiple_of(2) { 1.0 } else { -1.0 };
            let off = sign * f64::from(turn.div_ceil(2)) * 9.0;
            let is_last = self
                .placed
                .iter()
                .all(|one| one.row != it.row || one.start.beside <= it.start.beside);
            let has_loop = self.flow.links.iter().any(|(a, b, _)| a == b && *a == node);
            if is_last && (self.is_across || !has_loop) {
                let off = off.clamp(-it.size.along * 0.3, it.size.along * 0.3);
                let reach = self.reach(node, it.size.beside, it.size.along, off);
                let along = middle.along + off;
                return vec![Spot {
                    along,
                    beside: middle.beside + reach,
                }];
            }
            // Another node is in the way, so it leaves through the gap between two rows.
            let goes_on = self.placed[other].start.along > it.start.along;
            let sign = if goes_on { 1.0 } else { -1.0 };
            let off =
                (it.size.beside * 0.18 + off).clamp(-it.size.beside * 0.4, it.size.beside * 0.4);
            let reach = self.reach(node, it.size.along, it.size.beside, off);
            let (start, end) = self.rows[it.row];
            let gap = if goes_on { end + 14.0 } else { start - 14.0 };
            let beside = middle.beside + off;
            vec![
                Spot {
                    along: middle.along + sign * reach,
                    beside,
                },
                Spot { along: gap, beside },
            ]
        };
        let mut spots = leave(*from, *to);
        let arriving = leave(*to, *from);
        let turns = [
            spots[spots.len() - 1].along,
            arriving[arriving.len() - 1].along,
        ];
        spots.extend(turns.map(|along| Spot {
            along,
            beside: lane,
        }));
        spots.extend(arriving.into_iter().rev());
        let points: Vec<_> = spots.into_iter().map(|spot| self.xy(spot)).collect();
        let way = |(a, b): (f64, f64), (c, d): (f64, f64)| (c - a, d - b);
        let (x, y) = self.xy(Spot {
            along: (turns[0] + turns[1]) / 2.0,
            beside: lane,
        });
        Route {
            link,
            path: rounded(&points),
            leaves: way(points[0], points[1]),
            arrives: way(points[points.len() - 2], points[points.len() - 1]),
            points,
            label: label_of(what).map(|label| (x, y, label)),
        }
    }

    /// How far a node reaches from its middle, `off` beside the middle of that side.
    fn reach(&self, node: usize, size: f64, other: f64, off: f64) -> f64 {
        let part = (off.abs() / (other / 2.0)).min(1.0);
        match self.flow.nodes[node].shape {
            Shape::Diamond => size / 2.0 * (1.0 - part),
            Shape::Circle => size / 2.0 * (1.0 - part * part).sqrt(),
            _ => size / 2.0,
        }
    }

    fn drawing(&self, groups: &[(usize, [f64; 4])], routes: &[Route]) -> Drawing {
        let labels = routes.iter().filter_map(|route| {
            let (x, y, label) = route.label.as_ref()?;
            let (w, h) = (label.width, LABEL_HEIGHT);
            Some([x - w / 2.0, y - h / 2.0, w, h])
        });
        let points = routes.iter().flat_map(|route| &route.points);
        let nodes = (0..self.placed.len()).map(|node| self.corner(node));
        let all = nodes
            .chain(groups.iter().map(|(_, area)| *area))
            .chain(labels)
            .chain(points.map(|(x, y)| [*x, *y, 0.0, 0.0]));
        let [x, y, w, h] = around(all).unwrap_or_default();
        let mut svg = format!(
            "<g transform=\"translate({} {})\">",
            at(PAD - x),
            at(PAD - y)
        );
        for (group, area) in groups {
            rect(&mut svg, "group", *area, 12.0);
            let title = [&*self.flow.groups[*group].title];
            text(&mut svg, "title", area[0] + 12.0, area[1] + 14.0, &title);
        }
        for route in routes {
            self.link(&mut svg, route);
        }
        for (at, node) in self.flow.nodes.iter().enumerate() {
            self.node(&mut svg, at, node);
        }
        // Last, so that nothing hides one.
        for (x, y, label) in routes.iter().filter_map(|route| route.label.as_ref()) {
            let area = [
                x - label.width / 2.0,
                y - LABEL_HEIGHT / 2.0,
                label.width,
                LABEL_HEIGHT,
            ];
            rect(&mut svg, "tag", area, 6.0);
            text(&mut svg, "small", *x, *y, &[&label.text]);
        }
        svg.push_str("</g>");
        Drawing {
            kind: "Flowchart",
            about: self.about(),
            svg,
            width: w + PAD * 2.0,
            height: h + PAD * 2.0,
        }
    }

    fn link(&self, svg: &mut String, route: &Route) {
        let link = &self.flow.links[route.link].2;
        let class = match link.line {
            Line::Hidden => return,
            Line::Solid => "link",
            Line::Dashed => "link dashed",
            Line::Thick => "link thick",
        };
        let _ = write!(svg, "<path class=\"{class}\" d=\"{}\"></path>", route.path);
        let (Some(&first), Some(&last)) = (route.points.first(), route.points.last()) else {
            return;
        };
        if let Some(end) = link.end {
            tip(svg, end, last, route.arrives);
            if link.both {
                tip(svg, end, first, (-route.leaves.0, -route.leaves.1));
            }
        }
    }

    fn node(&self, svg: &mut String, at_: usize, node: &Node) {
        let [x, y, w, h] = self.corner(at_);
        let (middle, half) = (x + w / 2.0, y + h / 2.0);
        let corners = |svg: &mut String, class: &str, corners: &[(f64, f64)]| {
            let points: Vec<_> = corners
                .iter()
                .map(|(x, y)| format!("{},{}", at(*x), at(*y)))
                .collect();
            let _ = write!(
                svg,
                "<polygon class=\"{class}\" points=\"{}\"></polygon>",
                points.join(" ")
            );
        };
        let mut down = 0.0;
        match node.shape {
            Shape::Box => rect(svg, "node", [x, y, w, h], 8.0),
            Shape::Round => rect(svg, "node", [x, y, w, h], 14.0),
            Shape::Stadium => rect(svg, "node", [x, y, w, h], h / 2.0),
            Shape::Diamond => corners(
                svg,
                "node choice",
                &[(middle, y), (x + w, half), (middle, y + h), (x, half)],
            ),
            Shape::Hexagon => corners(
                svg,
                "node step",
                &[
                    (x + 14.0, y),
                    (x + w - 14.0, y),
                    (x + w, half),
                    (x + w - 14.0, y + h),
                    (x + 14.0, y + h),
                    (x, half),
                ],
            ),
            Shape::Circle => {
                let _ = write!(
                    svg,
                    "<circle class=\"node round\" cx=\"{}\" cy=\"{}\" r=\"{}\"></circle>",
                    at(middle),
                    at(half),
                    at(w / 2.0)
                );
            }
            Shape::Cylinder => {
                down = 6.0;
                let _ = write!(
                    svg,
                    "<path class=\"node store\" d=\"M{x},{top} v{tall} a{rx},8 0 0,0 {w},0 v-{tall}\"></path><ellipse class=\"node store\" cx=\"{cx}\" cy=\"{top}\" rx=\"{rx}\" ry=\"8\"></ellipse>",
                    x = at(x),
                    top = at(y + 8.0),
                    tall = at(h - 16.0),
                    rx = at(w / 2.0),
                    w = at(w),
                    cx = at(middle),
                );
            }
        }
        let lines: Vec<_> = self.lines[at_].iter().map(String::as_str).collect();
        text(svg, "name", middle, half + down, &lines);
    }

    /// Each link in words, then the nodes that stand alone.
    fn about(&self) -> String {
        let nodes = &self.flow.nodes;
        let name = |node: usize| nodes[node].label.replace('\n', " ");
        let shown = self
            .flow
            .links
            .iter()
            .filter(|(.., link)| link.line != Line::Hidden);
        let mut said: Vec<_> = shown
            .clone()
            .map(|(from, to, link)| {
                let (from, to) = (name(*from), name(*to));
                let way = match (link.end, link.both) {
                    (None, _) => "with",
                    (_, true) => "to and from",
                    _ => "to",
                };
                let label = link.label.replace('\n', " ");
                let label = if label.is_empty() {
                    label
                } else {
                    format!(" ({label})")
                };
                format!("{from} {way} {to}{label}")
            })
            .collect();
        let alone = (0..nodes.len()).filter(|node| {
            !shown
                .clone()
                .any(|(from, to, _)| from == node || to == node)
        });
        said.extend(alone.map(name));
        format!("Flowchart: {}", said.join("; "))
    }
}

fn tip(svg: &mut String, end: End, (x, y): (f64, f64), (dx, dy): (f64, f64)) {
    let length = dx.hypot(dy).max(0.001);
    let (x_, y_) = (x - dx / length * 4.0, y - dy / length * 4.0);
    match end {
        End::Arrow => head(svg, "tip", (x, y), (dx, dy)),
        End::Circle => {
            let _ = write!(
                svg,
                "<circle class=\"tip\" cx=\"{}\" cy=\"{}\" r=\"4\"></circle>",
                at(x_),
                at(y_)
            );
        }
        End::Cross => {
            let (a, b, c, d) = (at(x_ - 4.0), at(y_ - 4.0), at(x_ + 4.0), at(y_ + 4.0));
            let _ = write!(
                svg,
                "<path class=\"link\" d=\"M{a},{b} L{c},{d} M{c},{b} L{a},{d}\"></path>"
            );
        }
    }
}

/// Nodes of a row beside those they are linked with in the row before.
fn sort(flow: &Flow, rows: &mut [Vec<usize>], depth: &[usize], turned: bool) {
    let mut place = vec![0.0; depth.len()];
    let count = rows.len();
    for step in 0..count {
        let row = if turned { count - 1 - step } else { step };
        let mut nodes: Vec<(f64, usize)> = rows[row]
            .iter()
            .map(|&node| {
                let before = flow
                    .links
                    .iter()
                    .filter(|(from, to, _)| *to == node && depth[*from] < depth[node]);
                let before: Vec<f64> = before.map(|(from, ..)| place[*from]).collect();
                let sum = before.iter().sum::<f64>();
                (
                    if before.is_empty() {
                        0.0
                    } else {
                        sum / before.len() as f64
                    },
                    node,
                )
            })
            .collect();
        nodes.sort_by(|a, b| a.0.total_cmp(&b.0));
        for (at, (_, node)) in nodes.iter().enumerate() {
            // By their share of the row, as rows are centred.
            place[*node] = (at as f64 + 0.5) / nodes.len() as f64;
        }
        rows[row] = nodes.into_iter().map(|(_, node)| node).collect();
    }
}

/// Which strip each node stands in, so that no group shares a row of its strip with anything else.
fn bands(flow: &Flow, rows: &[Vec<usize>]) -> Vec<usize> {
    let outermost = |mut group: usize| {
        while let Some(outer) = flow.groups[group].inside {
            group = outer;
        }
        group
    };
    let mut row_of = vec![0; flow.nodes.len()];
    for (row, nodes) in rows.iter().enumerate() {
        for &node in nodes {
            row_of[node] = row;
        }
    }
    let group_of: Vec<_> = flow
        .nodes
        .iter()
        .map(|node| node.group.map(outermost))
        .collect();
    // The rows that groups take in each strip.
    let mut taken: Vec<Vec<(usize, usize)>> = vec![Vec::new()];
    let mut band_of = vec![0; flow.groups.len()];
    for (group, place) in band_of.iter_mut().enumerate() {
        let mine = (0..row_of.len()).filter(|&node| group_of[node] == Some(group));
        let mine: Vec<_> = mine.map(|node| row_of[node]).collect();
        let (Some(&low), Some(&high)) = (mine.iter().min(), mine.iter().max()) else {
            continue;
        };
        let is_free = |band: &Vec<(usize, usize)>| band.iter().all(|(a, b)| high < *a || low > *b);
        let band = taken.iter().position(is_free).unwrap_or(taken.len());
        if band == taken.len() {
            taken.push(Vec::new());
        }
        taken[band].push((low, high));
        *place = band;
    }
    let strangers = taken.len();
    (0..row_of.len())
        .map(|node| match group_of[node] {
            Some(group) => band_of[group],
            None => {
                let row = row_of[node];
                let is_free =
                    |band: &Vec<(usize, usize)>| band.iter().all(|(a, b)| row < *a || row > *b);
                taken.iter().position(is_free).unwrap_or(strangers)
            }
        })
        .collect()
}

/// The smallest box around all of these.
fn around(boxes: impl Iterator<Item = [f64; 4]>) -> Option<[f64; 4]> {
    let ends = boxes.map(|[x, y, w, h]| [x, y, x + w, y + h]);
    let [left, top, right, bottom] = ends.reduce(|a, b| {
        [
            a[0].min(b[0]),
            a[1].min(b[1]),
            a[2].max(b[2]),
            a[3].max(b[3]),
        ]
    })?;
    Some([left, top, right - left, bottom - top])
}

fn overlap([x, y, w, h]: [f64; 4], [a, b, c, d]: [f64; 4]) -> bool {
    x < a + c && a < x + w && y < b + d && b < y + h
}

/// A path of straight lines with round corners.
fn rounded(points: &[(f64, f64)]) -> String {
    let mut path = String::new();
    for (index, &(x, y)) in points.iter().enumerate() {
        let toward = |(a, b): (f64, f64)| {
            let length = (a - x).hypot(b - y).max(0.001);
            let short = (length / 2.0).min(8.0) / length;
            (x + (a - x) * short, y + (b - y) * short)
        };
        let before = index.checked_sub(1).and_then(|before| points.get(before));
        let _ = match (before, points.get(index + 1)) {
            (None, _) => write!(path, "M{},{}", at(x), at(y)),
            (_, None) => write!(path, " L{},{}", at(x), at(y)),
            (Some(&before), Some(&after)) => {
                let ((a, b), (c, d)) = (toward(before), toward(after));
                write!(
                    path,
                    " L{},{} Q{},{} {},{}",
                    at(a),
                    at(b),
                    at(x),
                    at(y),
                    at(c),
                    at(d)
                )
            }
        };
    }
    path
}
