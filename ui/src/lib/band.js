// @ts-nocheck
/* Ported from docs/ui/directions/backstage/band.js (OFL fonts, no CDN). Typed wrapper: ./avatar.tsx */
/* moshpit / backstage: one avatar system, role families, agents, icons and the band logo.
   avatar(spec) -> SVG string.
   spec = { family, seed }                       an agent: family look + seeded variant
        | { base, color, glyph, prop, ... }      a custom role, part by part
   Family fixes: base silhouette, badge colour, chest glyph (the SE role), prop.
   Seed varies:  hair, eyes, stitch accent (also colours the prop details). */
const BS = (function () {
  'use strict';
  var INK = '#17171C', BONE = '#F1E7CF';

  /* ---------- palette (badge and thread colours) ---------- */
  var PAL = {
    gold: '#E8B84A', cyan: '#45C1E6', acid: '#A5D447', violet: '#A98BEA', pink: '#F27AB6',
    teal: '#3BBFA6', amber: '#F29A4A', bone: BONE, steel: '#8FA6D6', ink: INK
  };

  /* ---------- base silhouettes, 64 x 64 ---------- */
  var BASES = {
    pick:    'M32 62 C20 51 5 33 6 18 C7 7 20 3 32 3 C44 3 57 7 58 18 C59 33 44 51 32 62Z',
    shield:  'M7 5 H57 V30 C57 46 45 55 32 62 C19 55 7 46 7 30Z',
    coffin:  'M21 3 H43 L56 19 L46 62 H18 L8 19Z',
    circle:  'M32 3 A29 29 0 1 1 31.99 3Z',
    square:  'M5 5 H59 V59 H5Z',
    hexagon: 'M32 3 L58 17 L58 47 L32 62 L6 47 L6 17Z',
    diamond: 'M32 2 L62 32 L32 62 L2 32Z',
    arch:    'M7 61 V27 C7 12 18 3 32 3 C46 3 57 12 57 27 V61Z',
    page:    'M7 3 H45 L58 16 V61 H7Z',
    octagon: 'M21 3 H43 L61 21 V43 L43 61 H21 L3 43 V21Z',
    ticket:  'M4 8 H60 V25 A7 7 0 0 0 60 39 V56 H4 V39 A7 7 0 0 0 4 25Z',
    round:   'M15 4 H49 A11 11 0 0 1 60 15 V49 A11 11 0 0 1 49 60 H15 A11 11 0 0 1 4 49 V15 A11 11 0 0 1 15 4Z'
  };

  /* ---------- hair: (f = figure ink, b = badge colour) ---------- */
  var HAIR = {
    longhair: function (f) { return '<path d="M20.5 29 C19 13 45 13 43.5 29 L46 47 L39.5 43 L39 33 L25 33 L24.5 43 L18 47Z" fill="' + f + '"/>'; },
    mohawk:   function (f) { return '<path d="M26.5 22 L24 9 L29.5 15 L32 2.5 L34.5 15 L40 9 L37.5 22Z" fill="' + f + '"/>'; },
    hood:     function (f, b) { return '<path d="M13 52 C13 28 20 11 32 6 C44 11 51 28 51 52Z" fill="' + f + '"/><ellipse cx="32" cy="30" rx="8.2" ry="10.5" fill="' + b + '"/>'; },
    beanie:   function (f, b) { return '<path d="M20.5 25 C20.5 10 43.5 10 43.5 25Z" fill="' + f + '"/><rect x="19.5" y="21.5" width="25" height="5.5" rx="1.5" fill="' + f + '"/><path d="M23 22v4.5M27 22v4.5M31 22v4.5M35 22v4.5M39 22v4.5" stroke="' + b + '" stroke-width="1.1"/><circle cx="32" cy="8.5" r="3.8" fill="' + f + '"/>'; },
    horns:    function (f, b) { return '<path d="M20 26 C20 13 44 13 44 26Z" fill="' + f + '"/><path d="M21.5 22 C12 21 8 12 10.5 4.5 C13.5 12 18 15 23.5 16Z M42.5 22 C52 21 56 12 53.5 4.5 C50.5 12 46 15 40.5 16Z" fill="' + f + '" stroke="' + b + '" stroke-width="1.2"/><path d="M20.5 23.5 H43.5" stroke="' + b + '" stroke-width="1.4"/>'; },
    bald:     function (f, b) { return '<path d="M25 22 C26.5 19.5 29 18.5 31 18.5" fill="none" stroke="' + b + '" stroke-width="1.6" stroke-linecap="round"/>'; },
    spikes:   function (f) { return '<path d="M21 26 L12 15 L23.5 19 L22 5.5 L29 16 L32 2 L35 16 L42 5.5 L40.5 19 L52 15 L43 26Z" fill="' + f + '"/>'; },
    bun:      function (f) { return '<path d="M20.5 27 C20 15 44 15 43.5 27 C40 21 25 21 20.5 27Z" fill="' + f + '"/><circle cx="32" cy="12" r="5.5" fill="' + f + '"/>'; }
  };

  /* ---------- eyes, drawn in the knock-out colour ---------- */
  var EYES = {
    slit:   function (c) { return '<path d="M26 28.6 L30.6 30.2 M38 28.6 L33.4 30.2" stroke="' + c + '" stroke-width="2.3" stroke-linecap="round"/>'; },
    shades: function (c) { return '<path d="M24.3 27 H39.7 V29.4 C39.7 31.6 36.9 32.6 35 31.2 L32 29.4 L29 31.2 C27.1 32.6 24.3 31.6 24.3 29.4Z" fill="' + c + '"/>'; },
    dots:   function (c) { return '<circle cx="28.3" cy="29.4" r="1.8" fill="' + c + '"/><circle cx="35.7" cy="29.4" r="1.8" fill="' + c + '"/>'; },
    visor:  function (c) { return '<rect x="22.5" y="27" width="19" height="3.8" rx="1.3" fill="' + c + '"/>'; },
    wink:   function (c) { return '<path d="M25.8 29.6 H30.4" stroke="' + c + '" stroke-width="2.2" stroke-linecap="round"/><circle cx="35.7" cy="29.4" r="1.9" fill="' + c + '"/>'; }
  };

  /* ---------- role glyphs on the chest (knocked out of the shirt), centre 32,54 ---------- */
  function st(d, c, wd) { return '<path d="' + d + '" fill="none" stroke="' + c + '" stroke-width="' + (wd || 2.4) + '" stroke-linecap="round" stroke-linejoin="round"/>'; }
  var GLYPHS = {
    star:      function (b) { return '<path d="M32 45 L34.4 50.6 L40.4 51 L35.8 54.9 L37.3 60.8 L32 57.6 L26.7 60.8 L28.2 54.9 L23.6 51 L29.6 50.6Z" fill="' + b + '"/>'; },
    layers:    function (b) { return '<path d="M32 45.5 L40.5 49.8 L32 54 L23.5 49.8Z" fill="' + b + '"/>' + st('M23.5 54 L32 58.3 L40.5 54', b, 2.3) + st('M23.5 58 L32 62.3 L40.5 58', b, 2.3); },
    list:      function (b) { return st('M24.5 48h1.2 M29.5 48h10 M24.5 53.5h1.2 M29.5 53.5h10 M24.5 59h1.2 M29.5 59h6.5', b, 2.6); },
    database:  function (b) { return '<ellipse cx="32" cy="47.6" rx="7" ry="2.6" fill="' + b + '"/>' + st('M25 47.6 V58.6 A7 2.6 0 0 0 39 58.6 V47.6 M25 53.1 A7 2.6 0 0 0 39 53.1', b, 2.3); },
    window:    function (b) { return st('M25 46.5 H39 A1.6 1.6 0 0 1 40.6 48.1 V58.9 A1.6 1.6 0 0 1 39 60.5 H25 A1.6 1.6 0 0 1 23.4 58.9 V48.1 A1.6 1.6 0 0 1 25 46.5Z M23.4 50.6 H40.6', b, 2.2) + st('M29.6 53.3 L27.4 55.5 L29.6 57.7 M34.4 53.3 L36.6 55.5 L34.4 57.7', b, 1.8); },
    eye:       function (b, f) { return '<path d="M23 54 C27.2 47.6 36.8 47.6 41 54 C36.8 60.4 27.2 60.4 23 54Z" fill="' + b + '"/><circle cx="32" cy="54" r="2.8" fill="' + f + '"/>'; },
    bug:       function (b, f) { return '<ellipse cx="32" cy="55.6" rx="4.8" ry="5.8" fill="' + b + '"/><circle cx="32" cy="48.2" r="2.8" fill="' + b + '"/>' + st('M27.2 52.5 L23.8 50.6 M27 56.3 L23.2 56.3 M27.5 59.8 L24.4 62 M36.8 52.5 L40.2 50.6 M37 56.3 L40.8 56.3 M36.5 59.8 L39.6 62', b, 1.9) + st('M32 51.2 V60.6', f, 1.2); },
    infinity:  function (b) { return st('M32 54 C29.4 50.2 23.8 49.8 23.8 54 C23.8 58.2 29.4 57.8 32 54 C34.6 50.2 40.2 49.8 40.2 54 C40.2 58.2 34.6 57.8 32 54Z', b, 2.7); },
    book:      function (b, f) { return '<path d="M32 49.2 C29.4 47.2 26.3 46.9 23.6 47.6 V59.4 C26.3 58.7 29.4 59 32 61 C34.6 59 37.7 58.7 40.4 59.4 V47.6 C37.7 46.9 34.6 47.2 32 49.2Z" fill="' + b + '"/>' + st('M32 49.5 V60.2', f, 1.3); },
    magnifier: function (b) { return st('M30.6 47.4 A5.2 5.2 0 1 1 30.59 47.4Z', b, 2.7) + st('M34.6 56.4 L39.6 61.4', b, 3.2); },
    swap:      function (b) { return st('M24 50 H38.5 M35 46.5 L38.5 50 L35 53.5 M40 58.5 H25.5 M29 55 L25.5 58.5 L29 62', b, 2.4); },
    crosshair: function (b) { return st('M32 47.8 A6.2 6.2 0 1 1 31.99 47.8Z M32 44.6 V48.4 M32 59.6 V63.4 M22.6 54 H26.4 M37.6 54 H41.4', b, 2.2) + '<circle cx="32" cy="54" r="1.6" fill="' + b + '"/>'; },
    bolt:      function (b) { return '<path d="M33.8 45 L26.3 54.6 L31.4 54.6 L29.4 62.4 L37.7 51.6 L32.6 51.6 L34.8 45Z" fill="' + b + '"/>'; },
    key:       function (b) { return st('M27.4 50 A4 4 0 1 1 27.39 50Z M31.4 54 H40.4 M37.4 54 V57.6 M40.4 54 V57', b, 2.4); },
    flame:     function (b) { return '<path d="M32 45.2 C36.2 49.4 39.2 52.6 39.2 56.2 C39.2 60 35.9 62.3 32 62.3 C28.1 62.3 24.8 60 24.8 56.2 C24.8 53.6 26.4 51.5 28.3 50.3 C28.3 52.6 29.5 54.1 31 54.4 C30 51.3 30.5 47.9 32 45.2Z" fill="' + b + '"/>'; },
    chat:      function (b, f) { return '<path d="M24 46.5 H40 A2.2 2.2 0 0 1 42.2 48.7 V57 A2.2 2.2 0 0 1 40 59.2 H31.4 L26.6 63 V59.2 H24 A2.2 2.2 0 0 1 21.8 57 V48.7 A2.2 2.2 0 0 1 24 46.5Z" fill="' + b + '"/>' + st('M29.6 50.8 C29.8 48.6 34.2 48.6 34.3 50.9 C34.4 52.6 32 52.8 32 54.6', f, 1.7) + '<circle cx="32" cy="56.9" r="1" fill="' + f + '"/>'; },
    pen:       function (b, f) { return '<path d="M32 45 L38.4 54.6 L34.6 61.4 H29.4 L25.6 54.6Z" fill="' + b + '"/>' + st('M32 45 V52.4', f, 1.3) + '<circle cx="32" cy="54" r="1.7" fill="' + f + '"/>'; },
    shieldk:   function (b, f) { return '<path d="M32 45.4 L39.6 48.2 V53.6 C39.6 57.8 36.4 60.6 32 62.2 C27.6 60.6 24.4 57.8 24.4 53.6 V48.2Z" fill="' + b + '"/>' + st('M28.8 54 L31.2 56.4 L35.4 51.6', f, 1.8); }
  };

  /* ---------- props: held or worn, outside the clip (f fill, b outline, a accent) ---------- */
  function out(d, f, b, wd) {
    return '<path d="' + d + '" fill="none" stroke="' + b + '" stroke-width="' + (wd + 2.4) + '" stroke-linecap="round"/>' +
           '<path d="' + d + '" fill="none" stroke="' + f + '" stroke-width="' + wd + '" stroke-linecap="round"/>';
  }
  var PROPS = {
    none: function () { return ''; },
    crown: function (f, b, a) { return '<path d="M22.5 19.5 L22 9.5 L27.3 14 L32 6 L36.7 14 L42 9.5 L41.5 19.5Z" fill="' + a + '" stroke="' + INK + '" stroke-width="1.8" stroke-linejoin="round"/><circle cx="32" cy="15" r="1.4" fill="' + INK + '"/>'; },
    bass: function (f, b, a) { return out('M47 62 L60 22', f, b, 3) + '<path d="M57.6 18.4 L62.8 20.4 L61.6 26.4 L57.4 25Z" fill="' + a + '" stroke="' + b + '" stroke-width="1.3"/><path d="M40 64 C38.4 57.4 42 52 46.6 53.6 C49 50 55.2 50.4 56.6 55 C58 59.6 54.6 64 49 64Z" fill="' + f + '" stroke="' + b + '" stroke-width="1.8"/><path d="M44.6 59.4 L51.4 57.2" stroke="' + a + '" stroke-width="2.2" stroke-linecap="round"/>'; },
    flyingv: function (f, b, a) { return out('M50 52 L61.5 20', f, b, 2.6) + '<path d="M59.4 16 L63.6 18.4 L62.2 23.4 L58.4 21.8Z" fill="' + a + '" stroke="' + b + '" stroke-width="1.3"/><path d="M38 64 L47 46.5 L51.6 53 L59.4 45.6 L55.6 64 L50 57.4Z" fill="' + f + '" stroke="' + b + '" stroke-width="1.8" stroke-linejoin="round"/><path d="M46.4 53 L50.4 58.6" stroke="' + a + '" stroke-width="1.8" stroke-linecap="round"/>'; },
    setsquare: function (f, b, a) { return '<path d="M42.5 63 L61.5 63 L61.5 36.5Z" fill="' + a + '" stroke="' + INK + '" stroke-width="2" stroke-linejoin="round"/><path d="M50 60 L58.4 60 L58.4 48.2Z" fill="' + INK + '"/><path d="M61.5 42 h-3 M61.5 47 h-2 M61.5 52 h-3 M61.5 57 h-2" stroke="' + INK + '" stroke-width="1.2"/>'; },
    clipboard: function (f, b, a) { return '<rect x="44" y="38.5" width="17.5" height="24.5" rx="2" fill="' + f + '" stroke="' + b + '" stroke-width="1.8"/><rect x="48.6" y="35.6" width="8.4" height="5.2" rx="1.3" fill="' + a + '" stroke="' + b + '" stroke-width="1.4"/><path d="M47.6 46 h10.4 M47.6 50.6 h10.4 M47.6 55.2 h7" stroke="' + b + '" stroke-width="1.7" stroke-linecap="round"/>'; },
    headphones: function (f, b, a) { return out('M19.5 31 C19 12 45 12 44.5 31', f, b, 3) + '<rect x="15.5" y="26" width="7" height="11" rx="2.5" fill="' + a + '" stroke="' + INK + '" stroke-width="1.6"/><rect x="41.5" y="26" width="7" height="11" rx="2.5" fill="' + a + '" stroke="' + INK + '" stroke-width="1.6"/>'; },
    drumsticks: function (f, b, a) { return out('M42 63 L58.6 31', f, b, 2.6) + out('M49.5 64 L62 36.4', f, b, 2.6) + '<circle cx="59" cy="30.2" r="2.6" fill="' + a + '" stroke="' + INK + '" stroke-width="1.3"/><circle cx="62.3" cy="35.6" r="2.6" fill="' + a + '" stroke="' + INK + '" stroke-width="1.3"/>'; },
    wrench: function (f, b, a) { return out('M44 63 L56 46', f, b, 4) + '<circle cx="57.6" cy="43.4" r="5.6" fill="' + a + '" stroke="' + INK + '" stroke-width="1.6"/><path d="M59.4 38.2 L58.4 42.6 L62.8 43.4" fill="' + INK + '" stroke="' + INK + '" stroke-width="2.6" stroke-linejoin="round"/>'; },
    quill: function (f, b, a) { return '<path d="M45 46 C47 30 53 17 61 9 C62 21 56 36 47 45Z" fill="' + a + '" stroke="' + INK + '" stroke-width="1.6" stroke-linejoin="round"/>' + out('M43 52 L58 15', f, b, 1.4); },
    spyglass: function (f, b, a) { return '<path d="M38 26.5 L59 18 L61.5 25.5 L39.5 32.5Z" fill="' + f + '" stroke="' + b + '" stroke-width="1.8" stroke-linejoin="round"/><path d="M45 24 L47 30.5 M52 21.3 L54 27.8" stroke="' + a + '" stroke-width="2"/>'; },
    mic: function (f, b, a) { return out('M45 63 L52 45', f, b, 2.6) + '<circle cx="53.6" cy="41" r="4.8" fill="' + a + '" stroke="' + INK + '" stroke-width="1.6"/><path d="M51 39.4 L56.3 42.4" stroke="' + INK + '" stroke-width="1"/>'; },
    torch: function (f, b, a) { return out('M46 63 L54 45', f, b, 3.2) + '<path d="M55.2 44 C50.6 40 51.6 34.4 56 28.6 C56 33 59.6 34.2 60.6 37.4 C61.6 40.8 59.4 44 55.2 44Z" fill="' + a + '" stroke="' + INK + '" stroke-width="1.5"/>'; },
    brush: function (f, b, a) { return out('M44.5 63 L55 44', f, b, 3) + '<path d="M54.4 44.6 C53 39.4 55.8 35 61.4 32.4 C61.8 37 60.6 41.4 57.6 45.6Z" fill="' + a + '" stroke="' + INK + '" stroke-width="1.5" stroke-linejoin="round"/>'; },
    lasso: function (f, b, a) { return out('M48 44 C45 52 50 57 45.5 63', f, b, 2.4) + '<ellipse cx="52.5" cy="38" rx="8.5" ry="5" fill="none" stroke="' + INK + '" stroke-width="4.6"/><ellipse cx="52.5" cy="38" rx="8.5" ry="5" fill="none" stroke="' + a + '" stroke-width="2.4"/>'; }
  };

  /* ---------- role families: the job, at a glance ---------- */
  var FAMILIES = {
    analyst:   { band: 'Talent scout',   plain: 'Analyst, interviewer', label: 'ANALYST',   base: 'ticket',  color: 'teal',   glyph: 'chat',      prop: 'mic',        hair: 'bun',      eyes: 'dots',   accent: 'gold' },
    designer:  { band: 'Album art',      plain: 'UI designer',          label: 'DESIGN',    base: 'round',   color: 'pink',   glyph: 'pen',       prop: 'brush',      hair: 'beanie',   eyes: 'shades', accent: 'cyan' },
    lead:      { band: 'Frontman',       plain: 'Lead agent',           label: 'LEAD',      base: 'pick',    color: 'gold',   glyph: 'star',      prop: 'crown',      hair: 'longhair', eyes: 'slit',   accent: 'bone' },
    architect: { band: 'Blueprint',      plain: 'Architect',            label: 'ARCHITECT', base: 'arch',    color: 'violet', glyph: 'layers',    prop: 'setsquare',  hair: 'bald',     eyes: 'visor',  accent: 'gold' },
    planner:   { band: 'Setlist writer', plain: 'Planner, spec writer', label: 'SPEC',      base: 'page',    color: 'bone',   glyph: 'list',      prop: 'clipboard',  hair: 'hood',     eyes: 'slit',   accent: 'violet' },
    backend:   { band: 'Bass',           plain: 'Backend developer',    label: 'BACKEND',   base: 'shield',  color: 'cyan',   glyph: 'database',  prop: 'bass',       hair: 'mohawk',   eyes: 'slit',   accent: 'gold' },
    frontend:  { band: 'Lead guitar',    plain: 'Frontend developer',   label: 'FRONTEND',  base: 'diamond', color: 'pink',   glyph: 'window',    prop: 'flyingv',    hair: 'spikes',   eyes: 'shades', accent: 'acid' },
    reviewer:  { band: 'Sound engineer', plain: 'Code reviewer',        label: 'REVIEW',    base: 'circle',  color: 'teal',   glyph: 'eye',       prop: 'headphones', hair: 'bald',     eyes: 'dots',   accent: 'bone' },
    qa:        { band: 'Drums',          plain: 'Tester, QA',           label: 'QA',        base: 'hexagon', color: 'acid',   glyph: 'bug',       prop: 'drumsticks', hair: 'spikes',   eyes: 'slit',   accent: 'pink' },
    devops:    { band: 'Roadie',         plain: 'DevOps',               label: 'DEVOPS',    base: 'coffin',  color: 'ink',    glyph: 'infinity',  prop: 'wrench',     hair: 'beanie',   eyes: 'visor',  accent: 'amber' },
    docs:      { band: 'Liner notes',    plain: 'Docs writer',          label: 'DOCS',      base: 'square',  color: 'amber',  glyph: 'book',      prop: 'quill',      hair: 'longhair', eyes: 'dots',   accent: 'cyan' },
    synths:    { band: 'Synths',         plain: 'Agentic engineer',     label: 'AGENTIC',   base: 'round',   color: 'cyan',   glyph: 'bolt',      prop: 'torch',      hair: 'mohawk',   eyes: 'visor',  accent: 'pink' },
    scout:     { band: 'Tour scout',     plain: 'Scout, research',      label: 'RESEARCH',  base: 'octagon', color: 'steel',  glyph: 'magnifier', prop: 'spyglass',   hair: 'horns',    eyes: 'slit',   accent: 'gold' },
    advisor:   { band: 'Tour manager',   plain: 'Advisor, tour manager', label: 'ADVISOR',  base: 'ticket',  color: 'amber',  glyph: 'crosshair', prop: 'lasso',      hair: 'beanie',   eyes: 'shades', accent: 'bone' }
  };
  var CUSTOM = {
    wrangler: { band: 'Migration wrangler', plain: 'Database migrations', label: 'MIGRATIONS', base: 'square',  color: 'acid', glyph: 'swap',      prop: 'lasso', hair: 'horns',  eyes: 'shades', accent: 'violet', custom: true },
    sniper:   { band: 'Perf sniper',        plain: 'Performance tuning',  label: 'PERF',       base: 'hexagon', color: 'pink', glyph: 'crosshair', prop: 'torch', hair: 'beanie', eyes: 'visor',  accent: 'gold',   custom: true }
  };

  /* ---------- seeded variants ---------- */
  function rng(seed) {
    var t = Math.imul(seed | 0, 2654435761) >>> 0;
    return function () { t += 0x6D2B79F5; var r = Math.imul(t ^ (t >>> 15), 1 | t); r ^= r + Math.imul(r ^ (r >>> 7), 61 | r); return ((r ^ (r >>> 14)) >>> 0) / 4294967296; };
  }
  var HAIR_KEYS = Object.keys(HAIR), EYE_KEYS = Object.keys(EYES);
  var ACCENTS = ['gold', 'cyan', 'acid', 'violet', 'pink', 'teal', 'amber', 'bone'];
  function hashStr(s) { var h = 0; for (var i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) | 0; return Math.abs(h); }

  /* resolve a spec into concrete parts */
  function resolve(spec) {
    spec = spec || {};
    var fam = FAMILIES[spec.family] || CUSTOM[spec.family] || {};
    var p = {
      base: spec.base || fam.base || 'circle', color: spec.color || fam.color || 'bone',
      glyph: spec.glyph || fam.glyph || 'star', prop: spec.prop || fam.prop || 'none',
      hair: fam.hair || 'bald', eyes: fam.eyes || 'slit', accent: fam.accent || 'gold'
    };
    var seed = spec.seed | 0;
    if (seed > 0) {
      var r = rng(seed * 97 + hashStr(spec.family || p.base + p.glyph));
      var hs = HAIR_KEYS.filter(function (k) { return k !== p.hair; });
      var es = EYE_KEYS.filter(function (k) { return k !== p.eyes; });
      var as = ACCENTS.filter(function (k) { return k !== p.color && k !== p.accent; });
      p.hair = hs[Math.floor(r() * hs.length)];
      p.eyes = r() < .3 ? p.eyes : es[Math.floor(r() * es.length)];
      p.accent = as[Math.floor(r() * as.length)];
    }
    ['hair', 'eyes', 'accent'].forEach(function (k) { if (spec[k]) p[k] = spec[k]; });
    p.seed = seed;
    return p;
  }

  function avatar(spec) {
    var p = resolve(spec), L = (spec && spec.layers) || 9;
    var b = PAL[p.color] || PAL.bone, f = p.color === 'ink' ? BONE : INK, a = PAL[p.accent] || PAL.gold;
    if (a === b) a = f;
    var eyeCol = p.hair === 'hood' ? f : b;
    var rough = 'url(#bs-rough-' + (p.seed % 4) + ')';
    var s = '<svg class="bsa" viewBox="0 0 68 68" aria-hidden="true">' +
      '<path d="' + BASES[p.base] + '" transform="translate(3 3)" fill="' + INK + '"/>' +
      '<g filter="' + rough + '">' +
      '<path d="' + BASES[p.base] + '" fill="' + b + '" stroke="' + INK + '" stroke-width="2.6" stroke-linejoin="round"/>' +
      (L >= 2 ? '<path d="' + BASES[p.base] + '" transform="translate(32 32) scale(.84) translate(-32 -32)" fill="none" stroke="' + INK + '" stroke-opacity=".55" stroke-width="4.2"/>' +
        '<path d="' + BASES[p.base] + '" transform="translate(32 32) scale(.84) translate(-32 -32)" fill="none" stroke="' + a + '" stroke-width="2" stroke-dasharray="3 2"/>' : '') +
      '<g clip-path="url(#bs-clip-' + p.base + ')">' +
        '<rect x="0" y="40" width="64" height="24" fill="url(#bs-ht-' + (p.color === 'ink' ? 'bone' : 'ink') + ')" opacity=".5"/>' +
        (L >= 3 ? '<path d="M11 64 C12 50 21 41 32 41 C43 41 52 50 53 64Z" fill="' + f + '"/><circle cx="32" cy="29" r="10.6" fill="' + f + '"/>' : '') +
        (L >= 4 ? HAIR[p.hair](f, b) : '') +
        (L >= 3 ? EYES[L >= 5 ? p.eyes : 'slit'](L >= 4 ? eyeCol : b) : '') +
        (L >= 6 ? GLYPHS[p.glyph](b, f) : '') +
      '</g>' +
      (L >= 7 ? PROPS[p.prop](f, b, a) : '') +
      '</g></svg>';
    return s;
  }

  function defs() {
    var clips = Object.keys(BASES).map(function (k) { return '<clipPath id="bs-clip-' + k + '"><path d="' + BASES[k] + '"/></clipPath>'; }).join('');
    var rough = [0, 1, 2, 3].map(function (i) {
      return '<filter id="bs-rough-' + i + '" x="-10%" y="-10%" width="120%" height="120%"><feTurbulence type="fractalNoise" baseFrequency="0.06" numOctaves="2" seed="' + (i * 7 + 3) + '"/><feDisplacementMap in="SourceGraphic" scale="1.4"/></filter>';
    }).join('');
    return '<pattern id="bs-ht-ink" width="3.2" height="3.2" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><circle cx="1.6" cy="1.6" r=".9" fill="' + INK + '"/></pattern>' +
      '<pattern id="bs-ht-bone" width="3.2" height="3.2" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><circle cx="1.6" cy="1.6" r=".9" fill="' + BONE + '"/></pattern>' + clips + rough;
  }

  /* ---------- states ---------- */
  var STATES = {
    working: { name: 'Shredding',      plain: 'Working',              icon: 'zap' },
    waiting: { name: 'Backstage',      plain: 'Waiting for approval', icon: 'hourglass' },
    stuck:   { name: 'Bad stage dive', plain: 'Stuck, needs help',    icon: 'alert' },
    done:    { name: 'Encore done',    plain: 'Done',                 icon: 'check' },
    paused:  { name: 'Amp off',        plain: 'Paused',               icon: 'pause' }
  };

  /* ---------- agents: persistent instances of a role ---------- */
  var AGENTS = {
    'A-01': { name: 'Captain Mainline',    family: 'lead',     seed: 0, worker: 'Claude Code', model: 'Opus',   state: 'working', on: 'Project', line: 'Reading the R-6 spec before it goes on stage', rules: ['process', 'review', 'security'], tools: ['Read', 'Grep', 'Decisions API'], prompt: 'Escalate anything touching money rules.', budget: '$40 / day' },
    'A-04': { name: 'Deadlock Dolly',      family: 'backend',  seed: 3, worker: 'Claude Code', model: 'Sonnet', state: 'stuck',   on: 'T-09', line: 'Per entry or per invoice? Needs you.', rules: ['python', 'process', 'security'], tools: ['Read', 'Edit', 'Bash (tests)'], prompt: 'None', budget: '$10 / task' },
    'A-09': { name: 'Backlog Baron',       family: 'planner',  seed: 2, worker: 'Claude Code', model: 'Opus',   state: 'waiting', on: 'R-6',  line: 'R-6 spec written. The Captain is reading.', rules: ['process', 'writing'], tools: ['Read', 'Grep', 'Write (specs)'], prompt: 'Max 6 acceptance criteria.', budget: '$15 / item' },
    'A-05': { name: 'Nitpick Nell',        family: 'reviewer', seed: 4, worker: 'Claude Code', model: 'Opus',   state: 'waiting', on: 'T-11', line: 'Sounds tight. Waiting for you to press it.', rules: ['python', 'review', 'security'], tools: ['Read', 'Grep', 'Bash (tests)'], prompt: 'Blocking findings need a file and line.', budget: '$5 / review' },
    'A-07': { name: 'Null Pointer Sister', family: 'backend',  seed: 1, worker: 'Claude Code', model: 'Opus',   state: 'working', on: 'T-14', line: 'pytest tests/test_reconcile.py', rules: ['python', 'process', 'security', 'strict TDD'], tools: ['Read', 'Edit', 'Bash (tests)', 'Bash (git local)'], prompt: 'Red, green, refactor. No code without a failing test.', budget: '$12 / task' },
    'A-08': { name: 'Garage Gus',          family: 'backend',  seed: 2, worker: 'Local model', model: 'qwen3-coder 30B', state: 'working', on: 'T-15', line: 'Editing scheduler.py on home-grown amps', rules: ['python', 'process'], tools: ['Read', 'Edit', 'Bash (tests)'], prompt: 'None', budget: '4 GPU h / task' },
    'A-10': { name: 'Edge Case Fang',      family: 'qa',       seed: 1, worker: 'Claude Code', model: 'Sonnet', state: 'working', on: 'R-7',  line: 'Hidden tests: 2 of 5 land', rules: ['process', 'review'], tools: ['Read', 'Bash (tests)'], prompt: 'Write the nasty input first.', budget: '$6 / item' },
    'A-11': { name: 'Rabbit Hole Rex',     family: 'scout',    seed: 3, worker: 'Claude Code', model: 'Haiku',  state: 'paused',  on: 'R-6',  line: 'Reading accounting CSV dialects', rules: ['process'], tools: ['Read', 'WebFetch'], prompt: 'Cite every source.', budget: '$3 / dig' },
    'A-03': { name: 'Rollback Riot',       family: 'devops',   seed: 2, worker: 'Claude Code', model: 'Sonnet', state: 'done',    on: 'T-13', line: 'Nightly CI is green. Mic drop.', rules: ['process', 'security'], tools: ['Read', 'Edit', 'Bash (ci)'], prompt: 'No prod access, ever.', budget: '$8 / task' },
    'A-21': { name: 'Follow Up Duchess', family: 'analyst', seed: 1, worker: 'Claude Code', model: 'Opus', state: 'working', on: 'Brief', line: 'Asking who signs off the index', rules: ['process', 'writing'], tools: ['Read', 'Write (brief)'], prompt: 'One question at a time. Never assume a user.', budget: '$10 / brief' },
    'A-31': { name: 'Kerning Thunder', family: 'designer', seed: 2, worker: 'Claude Code', model: 'Opus', state: 'waiting', on: 'Design v3', line: 'v3 is up. Waiting for your call.', rules: ['process', 'writing'], tools: ['Read', 'Write (mockups)', 'Screenshot'], prompt: 'Two clicks to any swap.', budget: '$20 / round' },
    'A-12': { name: 'Fuzz Havoc',          family: 'qa',       seed: 4, worker: 'Local model', model: 'qwen3-coder 30B', state: 'working', on: 'R-5', line: 'Throwing 10k random invoices at totals', rules: ['process', 'property tests'], tools: ['Read', 'Bash (tests)'], prompt: 'Hypothesis first, examples second.', budget: '3 GPU h / item' }
  };

  /* ---------- stage name generator, themed per role ---------- */
  var NAME_WORDS = {
    analyst: ['Follow Up', 'Twenty Questions', 'Small Print', 'Why Why', 'Fine Print'],
    designer: ['Kerning', 'Mood Board', 'Wireframe', 'Pixel Perfect', 'Whitespace'],
    lead: ['Mainline', 'Headliner', 'Big Merge', 'Main Stage', 'Ringleader'],
    architect: ['Blueprint', 'Monolith', 'Layer Cake', 'Schema', 'Load Bearing'],
    planner: ['Backlog', 'Setlist', 'Scope', 'Story Point', 'Acceptance'],
    backend: ['Null Pointer', 'Deadlock', 'Cache Miss', 'Query', 'Race Condition', 'Garage'],
    frontend: ['Pixel', 'Flexbox', 'Z-Index', 'Hover', 'Div Soup'],
    reviewer: ['Nitpick', 'LGTM', 'Diff', 'Blame', 'Second Opinion'],
    qa: ['Edge Case', 'Flaky', 'Fuzz', 'Assert', 'Off By One'],
    devops: ['Rollback', 'Pipeline', 'Uptime', 'Hotfix', 'Green Build'],
    docs: ['Footnote', 'README', 'Changelog', 'Typo', 'Docstring'],
    scout: ['Rabbit Hole', 'Recon', 'Deep Dive', 'Tab Hoarder', 'Source Check'],
    advisor: ['Detour', 'Itinerary', 'Soundcheck', 'Curfew', 'Load-In']
  };
  var NAME_TAILS = ['Riot', 'Thunder', 'Blaze', 'Fang', 'Havoc', 'Sister', 'Gus', 'Dolly', 'Baron', 'Rex', 'Nell', 'Von Volume', 'the Loud', 'Mayhem', 'Spike', 'Duchess'];
  function stageName(family, r) {
    r = r || Math.random;
    var ws = NAME_WORDS[family] || ['Wildcard', 'Mystery', 'Encore', 'Feedback'];
    return ws[Math.floor(r() * ws.length)] + ' ' + NAME_TAILS[Math.floor(r() * NAME_TAILS.length)];
  }

  /* ---------- icons (Lucide-style) and logo ---------- */
  var I = {
    home: '<path d="m3 9 9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M9 22V12h6v10"/>',
    map: '<path d="M14.1 5.6a2 2 0 0 0 1.8 0l3.7-1.9A1 1 0 0 1 21 4.6v12.8a1 1 0 0 1-.6.9l-4.5 2.3a2 2 0 0 1-1.8 0l-4.2-2.1a2 2 0 0 0-1.8 0l-3.7 1.8A1 1 0 0 1 3 19.4V6.6a1 1 0 0 1 .6-.9l4.5-2.3a2 2 0 0 1 1.8 0z"/><path d="M15 5.8v15M9 3.2v15"/>',
    users: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.9"/><path d="M16 3.1a4 4 0 0 1 0 7.8"/>',
    ticket: '<path d="M2 9a3 3 0 0 1 0 6v2a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-2a3 3 0 0 1 0-6V7a2 2 0 0 0-2-2H4a2 2 0 0 0-2 2Z"/><path d="M13 5v2M13 17v2M13 11v2"/>',
    scroll: '<path d="M15 12h-5M15 8h-5"/><path d="M19 17V5a2 2 0 0 0-2-2H4"/><path d="M8 21h12a2 2 0 0 0 2-2v-1a1 1 0 0 0-1-1H11a1 1 0 0 0-1 1v1a2 2 0 1 1-4 0V5a2 2 0 1 0-4 0v2a1 1 0 0 0 1 1h3"/>',
    activity: '<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>',
    userplus: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M19 8v6M22 11h-6"/>',
    sliders: '<path d="M21 4h-7M10 4H3M21 12h-9M8 12H3M21 20h-5M12 20H3M14 2v4M8 10v4M16 18v4"/>',
    power: '<path d="M12 2v10"/><path d="M18.4 6.6a9 9 0 1 1-12.77.04"/>',
    check: '<path d="M20 6 9 17l-5-5"/>',
    x: '<path d="M18 6 6 18M6 6l12 12"/>',
    pause: '<rect x="14" y="4" width="4" height="16" rx="1"/><rect x="6" y="4" width="4" height="16" rx="1"/>',
    zap: '<path d="M13 2 3 14h9l-1 8 10-12h-9l1-8z"/>',
    hourglass: '<path d="M5 22h14M5 2h14"/><path d="M17 22v-4.2a2 2 0 0 0-.6-1.4L12 12l-4.4 4.4a2 2 0 0 0-.6 1.4V22"/><path d="M7 2v4.2a2 2 0 0 0 .6 1.4L12 12l4.4-4.4a2 2 0 0 0 .6-1.4V2"/>',
    alert: '<path d="m21.7 18-8-14a2 2 0 0 0-3.5 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.7-3"/><path d="M12 9v4M12 17h.01"/>',
    mic: '<path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2M12 19v3"/>',
    flame: '<path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.4-.5-2-1-3-1.1-2.1-.2-4.1 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.2.4-2.3 1-3a2.5 2.5 0 0 0 2.5 2.5z"/>',
    disc: '<circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="2"/><path d="M6 12a6 6 0 0 1 6-6"/>',
    receipt: '<path d="M4 2v20l2-1 2 1 2-1 2 1 2-1 2 1 2-1 2 1V2l-2 1-2-1-2 1-2-1-2 1-2-1-2 1Z"/><path d="M16 8h-6a2 2 0 1 0 0 4h4a2 2 0 1 1 0 4H8M12 17.5v-11"/>',
    file: '<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M14 2v4a2 2 0 0 0 2 2h4M16 13H8M16 17H8"/>',
    dice: '<rect x="3" y="3" width="18" height="18" rx="3"/><path d="M8 8h.01M16 8h.01M12 12h.01M8 16h.01M16 16h.01" stroke-width="3"/>',
    refresh: '<path d="M3 12a9 9 0 0 1 15-6.7L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-15 6.7L3 16"/><path d="M8 16H3v5"/>',
    swords: '<path d="M14.5 17.5 3 6V3h3l11.5 11.5M13 19l6-6M16 16l4 4M19 21l2-2"/><path d="M14.5 6.5 18 3h3v3l-3.5 3.5M5 14l4 4M7 17l-3 3M3 19l2 2"/>',
    crown: '<path d="m2 4 3 12h14l3-12-6 7-4-7-4 7-6-7zM5 20h14"/>',
    cpu: '<rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><path d="M15 2v2M15 20v2M2 15h2M2 9h2M20 15h2M20 9h2M9 2v2M9 20v2"/>',
    cloud: '<path d="M17.5 19H9a7 7 0 1 1 6.7-9h1.8a4.5 4.5 0 1 1 0 9Z"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    neq: '<path d="M5 9h14M5 15h14M16 4 8 20"/>',
    equal: '<path d="M5 9h14M5 15h14"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    coins: '<circle cx="8" cy="8" r="6"/><path d="M18.1 10.4A6 6 0 1 1 10.3 18M7 6h1v4"/><path d="m16.7 13.9.7.7-2.8 2.8"/>',
    user: '<circle cx="12" cy="8" r="5"/><path d="M20 21a8 8 0 0 0-16 0"/>',
    flask: '<path d="M10 2v7.5L4.2 19a2 2 0 0 0 1.7 3h12.2a2 2 0 0 0 1.7-3L14 9.5V2M8.5 2h7M7 16h10"/>',
    bug: '<path d="m8 2 1.9 1.9M14.1 3.9 16 2M9 7.1V6a3 3 0 1 1 6 0v1.1"/><path d="M12 20c-3.3 0-6-2.7-6-6v-3a4 4 0 0 1 4-4h4a4 4 0 0 1 4 4v3c0 3.3-2.7 6-6 6M12 20v-9M6.5 9C4.6 8.8 3 7.1 3 5M6 13H2M3 21c0-2.1 1.7-3.9 3.8-4M20.97 5c0 2.1-1.6 3.8-3.5 4M22 13h-4M17.2 17c2.1.1 3.8 1.9 3.8 4"/>',
    rework: '<path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 0 11H11"/>',
    trophy: '<path d="M6 9H4.5a2.5 2.5 0 0 1 0-5H6M18 9h1.5a2.5 2.5 0 0 0 0-5H18M4 22h16M10 14.7V17c0 .6-.5 1-1 1.2-1.2.5-2 2-2 3.8M14 14.7V17c0 .6.5 1 1 1.2 1.2.5 2 2 2 3.8"/><path d="M18 2H6v7a6 6 0 0 0 12 0V2Z"/>',
    needle: '<path d="M4 20 18 6"/><circle cx="19.5" cy="4.5" r="2"/><path d="M14 4c-4 1-6 5-4 8s6 2 7 6"/>',
    target: '<circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="6"/><circle cx="12" cy="12" r="2"/>',
    msg: '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
    image: '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="9" cy="9" r="2"/><path d="m21 15-3.1-3.1a2 2 0 0 0-2.8 0L6 21"/>',
    paperclip: '<path d="m21.4 11.1-9.2 9.2a6 6 0 0 1-8.5-8.5l8.6-8.6a4 4 0 0 1 5.7 5.7l-8.6 8.6a2 2 0 0 1-2.8-2.8l8.5-8.5"/>',
    send: '<path d="M14.5 21.7a.5.5 0 0 0 .9 0L22 3.5a.5.5 0 0 0-.6-.6L3.3 9.5a.5.5 0 0 0 0 .9l7.6 3.1a2 2 0 0 1 1.1 1.1z"/><path d="m21.9 2.1-10.9 10.9"/>',
    pinmap: '<path d="M20 10c0 5-5.5 10.2-7.4 11.8a1 1 0 0 1-1.2 0C9.5 20.2 4 15 4 10a8 8 0 0 1 16 0"/><circle cx="12" cy="10" r="3"/>',
    columns: '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M12 3v18"/>',
    pen: '<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/>',
    home2: '<path d="M3 10 12 3l9 7v10a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z"/>'
  };
  /* "moshpit" band logo: angular strokes with spikes, chrome fill */
  var strokes = ['M20 64V18L38 43L56 18V64', 'M80 18H96L106 30V52L96 64H80L70 52V30Z', 'M154 18H126L118 26V35L126 41H146L154 47V56L146 64H117',
    'M166 14V66M202 14V66M166 41H202', 'M214 66V18H242L250 26V35L242 43H214', 'M264 14V66', 'M277 18H331M304 18V66'].join('');
  var spikes = ['15,61 25,61 20,94', '51,61 61,61 56,76', '15,21 20,3 25,21', '51,21 56,7 61,21', '149,22 152,13 160,8 158,21', '122,60 122,68 108,72',
    '161,17 166,2 171,17', '197,17 202,2 207,17', '161,63 171,63 166,78', '197,63 207,63 202,78', '209,63 219,63 214,82',
    '259,17 264,2 269,17', '259,63 269,63 264,78', '329,13 352,18 329,23', '279,13 268,18 279,23', '299,63 309,63 304,94'];
  var poly = spikes.map(function (p) { return '<polygon points="' + p + '"/>'; }).join('');
  var logo = '<symbol id="bs-logo" viewBox="0 -2 360 100">' +
    '<linearGradient id="bs-chrome" gradientUnits="userSpaceOnUse" x1="0" y1="10" x2="0" y2="72"><stop offset="0" stop-color="#FFF8E6"/><stop offset=".46" stop-color="#EBD9AE"/><stop offset=".5" stop-color="#A88F5E"/><stop offset=".62" stop-color="#D8C291"/><stop offset="1" stop-color="#FFF1CF"/></linearGradient>' +
    '<g fill="#0E1016" stroke="#0E1016" stroke-linejoin="miter" stroke-linecap="square"><path d="' + strokes + '" fill="none" stroke-width="17"/><g stroke-width="9">' + poly + '</g></g>' +
    '<g fill="url(#bs-chrome)" stroke="url(#bs-chrome)" stroke-linejoin="miter" stroke-linecap="square"><path d="' + strokes + '" fill="none" stroke-width="8.5"/><g stroke-width="1">' + poly + '</g></g>' +
    '</symbol>';

  function icon(n, cls) { return '<svg class="i ' + (cls || '') + '" aria-hidden="true"><use href="#i-' + n + '"/></svg>'; }

  /* avatar wrapped with a state pin: the HTML unit every page uses */
  function av(spec, state, size, cls) {
    var stt = STATES[state];
    return '<span class="av ' + (state ? 's-' + state : '') + ' ' + (cls || '') + '" style="--s:' + size + 'px">' + avatar(spec) +
      (stt ? '<span class="pin" title="' + stt.plain + '">' + icon(stt.icon) + '</span>' : '') + '</span>';
  }
  function agentAv(id, size, state, cls) { var a = AGENTS[id]; return av({ family: a.family, seed: a.seed }, state === undefined ? a.state : state, size, cls); }
  function famOf(key) { return FAMILIES[key] || CUSTOM[key]; }

  /* ---------- shared chrome: rail + theme switch ---------- */
  var NAV = [
    ['home', 'index.html', 'home', 'The jacket', 'Home'],
    ['passes', '#', 'ticket', 'Backstage', 'Approvals for this project', 5],
    ['tour', '#', 'map', 'Tour', 'Roadmap and milestones'],
    ['intake', 'intake.html', 'msg', 'Soundcheck', 'Intake interview and brief'],
    ['design', 'design-review.html', 'image', 'Album art', 'Design review'],
    ['band', 'avatars.html', 'users', 'The band', 'Roles and agents'],
    ['faceoff', 'compare.html', 'swords', 'Face-off', 'Compare agents'],
    ['sets', '#', 'activity', 'Sets', 'Runs and audit log'],
    ['hire', 'create-agent.html', 'userplus', 'Hire', 'New agent or role']
  ];
  function rail(active) {
    return '<nav class="rail" aria-label="Main"><svg class="logo-mini" viewBox="10 -4 53 100" aria-hidden="true"><use href="#bs-logo" width="360" height="100"/></svg>' +
      NAV.map(function (n) {
        return '<a class="pin-nav' + (n[0] === active ? ' on' : '') + '" href="' + n[1] + '" aria-label="' + n[4] + '">' + icon(n[2]) +
          (n[5] ? '<span class="count">' + n[5] + '</span>' : '') + '<span class="tip">' + n[3] + '<small>' + n[4] + '</small></span></a>';
      }).join('') +
      '<span class="grow"></span><a class="pin-nav" href="#" aria-label="Settings">' + icon('sliders') + '<span class="tip">Soundboard<small>Settings</small></span></a></nav>';
  }
  function themeSwitch() {
    var t = document.documentElement.getAttribute('data-theme') || 'neon';
    return '<div class="seg2" role="group" aria-label="Theme">' +
      '<button data-theme-set="neon" aria-pressed="' + (t === 'neon') + '">' + icon('zap') + 'Stage<span class="hc" role="tooltip"><b>Dark neon theme</b><br>Lights down, amps up.</span></button>' +
      '<button data-theme-set="jacket" aria-pressed="' + (t === 'jacket') + '">' + icon('needle') + 'Jacket<span class="hc" role="tooltip"><b>Denim theme</b><br>Patches on a battle jacket.</span></button></div>';
  }

  function knob() {
    return '<div class="knob" tabindex="0" aria-label="Claude plan: 62 percent of session used, resets 15:40"><svg viewBox="0 0 56 56" aria-hidden="true">' +
      '<path d="M11.4 44.6 A23 23 0 1 1 44.6 44.6" fill="none" stroke="#0e1016" stroke-width="6" stroke-linecap="round"/>' +
      '<path d="M11.4 44.6 A23 23 0 1 1 44.6 44.6" fill="none" stroke="#E8B84A" stroke-width="4" stroke-linecap="round" pathLength="100" stroke-dasharray="62 100"/>' +
      '<circle cx="28" cy="28" r="15" fill="#17171C" stroke="#0e1016" stroke-width="2"/><line x1="28" y1="28" x2="38.8" y2="21.1" stroke="#F1E7CF" stroke-width="2.6" stroke-linecap="round"/>' +
      '<text x="28" y="53" text-anchor="middle" font-family="Barlow Condensed" font-weight="700" font-size="10" fill="#F1E7CF">62</text></svg>' +
      '<span class="hc" role="tooltip"><b>Amp volume</b><dl><dt>Claude plan</dt><dd>62% of session</dd><dt>Resets</dt><dd>15:40</dd><dt>This week</dt><dd>38%</dd></dl></span></div>';
  }

  function mount() {
    var sprite = '<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>' + defs() + '</defs>' + logo +
      Object.keys(I).map(function (k) { return '<symbol id="i-' + k + '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' + I[k] + '</symbol>'; }).join('') + '</svg>';
    document.body.insertAdjacentHTML('afterbegin', sprite);
    var railSlot = document.querySelector('[data-rail]');
    if (railSlot) railSlot.outerHTML = rail(railSlot.getAttribute('data-rail'));
    [].forEach.call(document.querySelectorAll('[data-theme-switch]'), function (el) { el.outerHTML = themeSwitch(); });
    [].forEach.call(document.querySelectorAll('[data-knob]'), function (el) { el.outerHTML = knob(); });
    document.addEventListener('click', function (e) {
      var b = e.target.closest('[data-theme-set]'); if (!b) return;
      var t = b.getAttribute('data-theme-set');
      document.documentElement.setAttribute('data-theme', t);
      try { localStorage.setItem('bs-theme', t); } catch (x) {}
      [].forEach.call(document.querySelectorAll('[data-theme-set]'), function (o) { o.setAttribute('aria-pressed', o.getAttribute('data-theme-set') === t); });
    });
    /* hydrate declarative slots: data-agent="A-07" or data-fam="backend" [data-seed] [data-state] data-size */
    [].forEach.call(document.querySelectorAll('[data-agent],[data-fam]'), function (el) {
      var size = +el.getAttribute('data-size') || 48, state = el.getAttribute('data-state');
      var html = el.hasAttribute('data-agent') ? agentAv(el.getAttribute('data-agent'), size, state === null ? undefined : state)
        : av({ family: el.getAttribute('data-fam'), seed: +el.getAttribute('data-seed') || 0 }, state, size);
      el.insertAdjacentHTML('afterbegin', html);
    });
  }

  return { avatar: avatar, resolve: resolve, av: av, agentAv: agentAv, icon: icon, mount: mount, stageName: stageName, rng: rng, famOf: famOf,
    I: I, defs: defs, logo: logo, PAL: PAL, BASES: BASES, HAIR: HAIR, EYES: EYES, GLYPHS: GLYPHS, PROPS: PROPS, ACCENTS: ACCENTS,
    FAMILIES: FAMILIES, CUSTOM: CUSTOM, STATES: STATES, AGENTS: AGENTS, NAME_WORDS: NAME_WORDS };
})();
export default BS;
