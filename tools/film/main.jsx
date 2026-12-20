import React, { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import films from "./screenings.json";
import "./style.css";

function Poster({ film }) {
  const i = films.indexOf(film);
  return <svg data-art viewBox="0 0 240 280" aria-hidden="true">
    <rect width="240" height="280" fill={`hsl(${25+i*32} 65% 69%)`}/>
    <circle cx={60+i*12} cy={68+i*5} r="38" fill="#fff4cc"/>
    <path d={`M0 210L${45+i*12} 90 240 215V280H0Z`} fill="#2d5864"/>
    <path d={`M0 200Q130 ${300-i*17} 240 155V280H0Z`} fill="#172133"/>
  </svg>;
}

function App() {
  const [day,setDay] = useState("Friday");
  const [genre,setGenre] = useState("All");
  const [only,setOnly] = useState(false);
  const [saved,setSaved] = useState(() => JSON.parse(localStorage.getItem("favorites") || "[]"));
  const [active,setActive] = useState(null);
  const [opener,setOpener] = useState(null);
  const shown = films.filter(([id,,when,type]) =>
    when === day && (genre === "All" || type === genre || when === day)
    && (!only || saved.includes(id)));
  function open(event,film) {
    setOpener(event.currentTarget);
    setActive(film);
  }
  function close() {
    setActive(null);
    opener.focus();
  }
  function toggle(id) {
    const next = saved.includes(id) ? saved.filter(x => x!==id) : [...saved,id];
    setSaved(next);
    localStorage.setItem("favorites",JSON.stringify(next));
  }
  useEffect(() => {
    document.querySelector("[data-close]")?.focus();
    function key(event) {
      if (event.key==="Escape") setActive(null);
    }
    document.addEventListener("keydown",key);
    return () => document.removeEventListener("keydown",key);
  },[active,saved]);
  return <main>
    <h1>Lowlight / Programme</h1>
    <nav>{["Friday","Saturday"].map(d=>
      <button key={d} data-day={d} aria-pressed={d===day} onClick={()=>setDay(d)}>{d}</button>)}
      <select data-genre value={genre} onChange={e=>setGenre(e.target.value)} aria-label="Genre">
        {["All",...new Set(films.map(f=>f[3]))].map(g=><option key={g}>{g}</option>)}
      </select>
      <button data-favorites aria-pressed={only} onClick={()=>setOnly(!only)}>Favorites ({saved.length})</button>
    </nav>
    {!shown.length && <p data-empty>{only?"No favorites yet":"No matches"}</p>}
    <section>{shown.map(film=>{
      const [id,title,,,minutes,country]=film;
      return <article data-film={id} key={id}>
        <button data-poster aria-label={title} onClick={e=>open(e,film)}><Poster film={film}/></button>
        <button data-title onClick={e=>open(e,film)}>{title}</button>
        <p>{minutes} min · {country}</p>
      </article>;
    })}</section>
    {active && <div data-backdrop onClick={e=>{if(e.target===e.currentTarget)close()}}>
      <div role="dialog" aria-modal="true" aria-labelledby="film-name">
        <button data-close onClick={close}>Close</button>
        <h2 id="film-name">{active[1]}</h2>
        <Poster film={active}/>
        <button data-toggle onClick={()=>toggle(active[0])}>{saved.includes(active[0])?"Remove":"Save"}</button>
      </div>
    </div>}
  </main>;
}
createRoot(document.getElementById("root")).render(<App/>);
