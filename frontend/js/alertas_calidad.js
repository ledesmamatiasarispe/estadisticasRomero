const ALERTAS_CALIDAD = {
  probeta: { campo: 'pide_probeta_traccion', ruta: 'probeta_traccion', titulo: 'Probeta de tracción',
    etiqueta: 'Probeta', icono: '🔬', color: 'purple' },
  dureza: { campo: 'pide_dureza_lote', ruta: 'dureza_lote', titulo: 'Tomar dureza por lote',
    etiqueta: 'Dureza por lote', icono: '◆', color: 'yellow' },
};

function _alertasCalidadConsultar(tipo, meses) {
  const ruta = '/api/alertas/' + ALERTAS_CALIDAD[tipo].ruta;
  return api(tipo === 'probeta' ? ruta + '?' + new URLSearchParams({meses}) : ruta);
}

async function _kioskCargarAlertasCalidad(config, anteriores) {
  const listas = await Promise.all(Object.keys(ALERTAS_CALIDAD).map(async tipo => {
    const meses = config.slidesMeses?.[tipo] ?? config._dfltM ?? 6;
    try {
      const rows = await _alertasCalidadConsultar(tipo, meses);
      return rows.map(row => ({...row, tipo_alerta: tipo}));
    } catch {
      return anteriores.filter(alerta => alerta.tipo_alerta === tipo);
    }
  }));
  return listas.flat();
}

function _kioskMostrarAlertaCalidad(alerta, posicion, total) {
  const barra = $id('kiosk-alerts');
  if (!barra || !alerta) return;
  const meta = ALERTAS_CALIDAD[alerta.tipo_alerta];
  barra.dataset.alertaCalidad = alerta.tipo_alerta;
  $id('kiosk-alert-icon').textContent = meta.icono;
  const material = [alerta.material_agregados, alerta.material_norma].filter(Boolean).join(' — ');
  const entrega = alerta.fecha_entrega ? 'Entrega ' + fmtFechaCorta(alerta.fecha_entrega) : '';
  $id('kiosk-alert-text').textContent = [meta.titulo + ' — ' + (alerta.nombrepieza || '?'),
    alerta.cliente_nombre, 'OT #' + alerta.ot_id, material, entrega].filter(Boolean).join('  ·  ');
  $id('kiosk-alert-counter').textContent = (posicion + 1) + ' / ' + total;
}

let _kioskAlertasCalidad = [];
let _kioskAlertaIndice = 0;
let _kioskAlertaSlide = '';
let _kioskAlertasTimer = null;
let _kioskAlertasUltimaConsulta = 0;

function _kioskStartAlerts() {
  _kioskStopAlerts();
  _kioskAlertaSlide = '';
  _kioskAlertasTimer = setInterval(() => {
    _kioskAlertaIndice++;
    _kioskRenderAlertasCalidad();
    if (Date.now() - _kioskAlertasUltimaConsulta >= 30_000) _kioskActualizarAlertasCalidad();
  }, 6000);
  _kioskActualizarAlertasCalidad();
}

function _kioskStopAlerts() {
  clearInterval(_kioskAlertasTimer);
  _kioskAlertasTimer = null;
  _kioskAlertasCalidad = [];
  _kioskAlertaIndice = 0;
  _kioskRenderAlertasCalidad();
}

async function _kioskActualizarAlertasCalidad() {
  const timer = _kioskAlertasTimer;
  _kioskAlertasUltimaConsulta = Date.now();
  const alertas = await _kioskCargarAlertasCalidad(_kioskGetConfig(), _kioskAlertasCalidad);
  if (_kioskAlertasTimer !== timer) return;
  _kioskAlertasCalidad = alertas;
  _kioskRenderAlertasCalidad();
}

function _kioskCambiarSlideAlerta(id) {
  _kioskAlertaSlide = id;
  _kioskAlertaIndice = 0;
  _kioskRenderAlertasCalidad();
}

function _kioskRenderAlertasCalidad() {
  const visibles = _kioskAlertasCalidad.filter(alerta => alerta.tipo_alerta !== _kioskAlertaSlide);
  const barra = $id('kiosk-alerts');
  if (!barra) return;
  const hayAlertas = visibles.length > 0;
  document.body.classList.toggle('has-kiosk-alerts', hayAlertas);
  barra.classList.toggle('visible', hayAlertas);
  if (!hayAlertas) return;
  const indice = _kioskAlertaIndice % visibles.length;
  _kioskMostrarAlertaCalidad(visibles[indice], indice, visibles.length);
}

async function _kioskCargarPaginaAlertaCalidad(slide, config, meses) {
  const tipos = slide.id === 'probeta' && !config.enabled.includes('dureza')
    ? ['probeta', 'dureza'] : [slide.id];
  const listas = await Promise.allSettled(tipos.map(tipo => _alertasCalidadConsultar(tipo, meses)));
  if (listas.every(lista => lista.status === 'rejected')) throw listas[0].reason;

  const porOT = new Map();
  const errores = [];
  listas.forEach((lista, i) => {
    const tipo = tipos[i];
    if (lista.status === 'rejected') {
      errores.push(ALERTAS_CALIDAD[tipo].titulo);
      return;
    }
    for (const row of lista.value) {
      if (!porOT.has(row.ot_id)) porOT.set(row.ot_id, {...row, alertas: []});
      porOT.get(row.ot_id).alertas.push(tipo);
    }
  });

  const pantalla = tipos.length > 1 ? {...slide, label: 'Controles de calidad'} : slide;
  return _kioskPaginaAlertaCalidad(pantalla, [...porOT.values()], tipos.length > 1, errores);
}

function _kioskPaginaAlertaCalidad(slide, rows, variosControles, errores) {
  const meta = ALERTAS_CALIDAD[slide.id];
  const errorHtml = errores.map(titulo => `<div class="empty-ktv">No se pudo cargar ${titulo}.</div>`).join('');
  if (!rows.length) return _kioskWrap(slide, '', '', errorHtml || '<div class="empty-ktv">Sin OT pendientes</div>');
  const html = valor => String(valor ?? '—').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const tbody = rows.map(r => {
    const material = [r.material_agregados, r.material_norma].filter(Boolean).join(' — ');
    const dias = r.fecha_entrega ? Math.round((new Date(r.fecha_entrega) - new Date()) / 86400000) : null;
    const plazo = dias == null ? '—' : dias <= 0 ? `<strong class="c-red">${dias === 0 ? 'HOY' : '−' + Math.abs(dias) + 'd'}</strong>`
      : `<span class="${dias <= 7 ? 'c-yellow' : ''}">+${dias}d</span>`;
    return `<tr>
      <td><code style="color:var(--${ALERTAS_CALIDAD[r.alertas[0]].color})">#${html(r.ot_id)}</code></td>
      <td><div style="font-weight:600">${html(r.nombrepieza)}</div>${r.codigo_pieza ? `<div style="font-size:12px;color:var(--muted)">${html(r.codigo_pieza)}</div>` : ''}</td>
      ${variosControles ? `<td>${r.alertas.map(tipo => {
        const alerta = ALERTAS_CALIDAD[tipo];
        return `<div class="c-${alerta.color}" data-alerta-calidad="${tipo}">${alerta.icono} ${alerta.etiqueta}</div>`;
      }).join('')}</td>` : ''}
      <td style="font-size:13px">${html(r.cliente_nombre)}</td>
      <td style="font-size:12px;white-space:nowrap">${html(material || '—')}</td>
      <td style="text-align:right">${html(r.cantidad)}</td>
      <td style="white-space:nowrap;font-size:13px">${fmtFechaCorta(r.fecha_entrega)}</td>
      <td style="text-align:right">${plazo}</td>
    </tr>`;
  }).join('');
  return _kioskWrap(slide, `${rows.length} OT activas`, _kioskKpi('OT pendientes', rows.length, variosControles ? '' : 'c-' + meta.color),
    `${errorHtml}<table><thead><tr><th>OT</th><th>Pieza</th>${variosControles ? '<th>Control pendiente</th>' : ''}<th>Cliente</th><th>Material</th>
    <th style="text-align:right">Cant.</th><th>Entrega</th><th style="text-align:right">Días</th>
    </tr></thead><tbody>${tbody}</tbody></table>`);
}
