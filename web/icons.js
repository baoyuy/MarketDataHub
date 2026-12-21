const paths = {
  ai: '<path d="M10 3c1 7 2 8 9 9-7 1-8 2-9 9-1-7-2-8-9-9 7-1 8-2 9-9ZM19 2v6m-3-3h6M19 17v4m-2-2h4"/>',
  bell: '<path d="M5 10a7 7 0 0 1 14 0c0 6 2 6 2 7H3c0-1 2-1 2-7zm5 10a2.5 2.5 0 0 0 4 0"/>',
  layers: '<path d="M2 7l10-5 10 5-10 5L2 7zm0 5 10 5 10-5M2 17l10 5 10-5"/>',
  radar: '<path d="M21 12a9 9 0 1 1-9-9m5 9a5 5 0 1 1-5-5m0 5 8-8"/><circle cx="12" cy="12" r="1"/>',
  grid: '<rect x="3" y="3" width="7" height="7" rx="1.4"/><rect x="14" y="3" width="7" height="7" rx="1.4"/><rect x="3" y="14" width="7" height="7" rx="1.4"/><rect x="14" y="14" width="7" height="7" rx="1.4"/>',
  target: '<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1"/>',
  pulse: '<path d="M2 12h5l3-9 4 18 3-9h5"/>',
  refresh: '<path d="M20 5v5h-5M4 19v-5h5M4.5 9a8 8 0 0 1 14.9-.5M19.5 15a8 8 0 0 1-14.9.5"/>',
  check: '<path d="m5 12 5 5L20 7" stroke-width="2.5"/>',
  history: '<path d="M3 5v5h5M3.3 10a9 9 0 1 1 .5 6M12 7v5l3 2"/>',
  release: '<path d="M3 4a1 1 0 0 1 1-1h7l10 10-8 8L3 11Z"/><circle cx="7.5" cy="7.5" r="1.25"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/>',
  moon: '<path d="M20.7 14A9 9 0 0 1 10 3.3 9 9 0 1 0 20.7 14Z"/>',
  chevron: '<path d="m6 9 6 6 6-6"/>', arrow: '<path d="M4 12h16m-6-6 6 6-6 6"/>',
  up: '<path d="m5 17 14-14m-12 0h12v12"/>', down: '<path d="m5 6 14 14m-12 0h12V8"/>',
  trend: '<path d="M3 3v17h18M6 14l4-5 4 3 6-8m-5 0h5v5"/>',
  wave: '<path d="M2 15c4 0 4-10 8-10s3 14 7 14c3 0 3-8 5-8"/>',
  candle: '<path d="M7 3v4m0 9v5m10-18v7m0 8v3"/><rect x="4" y="7" width="6" height="9" rx="1"/><rect x="14" y="10" width="6" height="8" rx="1"/>',
  area: '<path d="m2 16 6-8 6 4 8-9M2 20h20"/>',
  expand: '<path d="M3 9V4h5m8 0h5v5M3 15v5h5m8 0h5v-5"/>',
  shrink: '<path d="M8 4v5H3m18 0h-5V4M8 20v-5H3m18 0h-5v5"/>',
  star: '<path d="m12 2 3.2 6.3 7 1-5.1 5 1.2 7-6.3-3.4-6.3 3.4 1.2-7-5.1-5 7-1Z"/>',
  search: '<circle cx="10.5" cy="10.5" r="7"/><path d="m16 16 5 5"/>',
  book: '<path d="M4 5h3m4 0h9M4 12h3m4 0h9M4 19h3m4 0h9" stroke-width="2.5"/>',
  levels: '<g stroke="none" fill="currentColor"><path class="depth asks" d="M2 2h9v9H2z"/><path class="depth bids" d="M2 13h9v9H2z"/><path d="M14 2h8v2h-8zm0 6h8v2h-8zm0 6h8v2h-8zm0 6h8v2h-8z"/></g>',
  database: '<ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v14c0 4 16 4 16 0V5M4 12c0 4 16 4 16 0"/>',
  close: '<path d="M5 5l14 14M5 19 19 5"/>'
};

function icon(name) {
  const node = document.createElement('i');
  node.setAttribute('aria-hidden', 'true');
  node.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${paths[name]}</svg>`;
  return node;
}

document.querySelectorAll('[data-icon]').forEach((node) => node.replaceWith(icon(node.dataset.icon)));

const marks = {
  BTC: ['#f7931a', '<g transform="rotate(14 16 16)" stroke="white"><path d="M10 8h8c6 0 6 7 0 7H12h7c6 0 6 8 0 8h-9M13 8v15" fill="none" stroke-width="2.9"/><path d="M15 4v4m4-4v4m-4 15v4m4-4v4" stroke-width="1.7"/></g>'],
  ETH: ['#627eea', '<path d="M16 3 8 16l8 5 8-5zM8 18l8 11 8-11-8 5z"/><path d="M16 3v18l8-5zm0 20v6l8-11z" fill="#bfcfff"/>'],
  SOL: ['#171426', '<path d="M9 7h17l-4 4H5z" fill="#38efc5"/><path d="M5 14h17l4 4H9z" fill="#6facf4"/><path d="M9 21h17l-4 4H5z" fill="#bd86ff"/>'],
  BNB: ['#efb721', '<path d="m16 4 7 7-3 3-4-4-4 4-3-3zm0 24-7-7 3-3 4 4 4-4 3 3zM4 16l3-3 3 3-3 3zm18 0 3-3 3 3-3 3zm-9 0 3-3 3 3-3 3z"/>'],
  XRP: ['#344151', '<path d="m6 7 6.5 6a5 5 0 0 0 7 0L26 7M6 25l6.5-6a5 5 0 0 1 7 0l6.5 6" fill="none" stroke="white" stroke-width="2.6"/>'],
  DOGE: ['#be9538', '<path d="M9 7h7a9 9 0 1 1 0 18H9m3-18v18M7 16h12" fill="none" stroke="white" stroke-width="2.6"/>'],
  FRAX: ['#485266', '<circle cx="16" cy="16" r="8" fill="none" stroke="white" stroke-width="3"/><path d="m6 6 4 4m12 12 4 4M6 26l4-4m12-12 4-4" stroke="white" stroke-width="3"/>'],
  CLO: ['#7065e8']
};

function tokenIcon(base) {
  const element = document.createElement('span');
  element.className = 'coin';
  element.setAttribute('aria-hidden', 'true');
  const [tone, graphic] = marks[base] || [];
  if (tone) element.style.setProperty('--coin', tone);
  if (graphic) element.innerHTML = `<svg viewBox="0 0 32 32" fill="white">${graphic}</svg>`;
  else element.textContent = base[0];
  return element;
}
