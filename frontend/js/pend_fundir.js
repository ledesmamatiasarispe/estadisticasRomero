// pend_fundir.js — Pendiente de fundir por material: grafico, calendario (mes/anio),
// impresion y drill-down de OTs. Modulo compartido entre index.html y kiosk.html --
// UNICA fuente de esta funcionalidad, no se duplica en ninguno de los dos.
//
// Dependencias que el documento que lo carga debe definir ANTES de este script:
//   $id(id), api(path), fmt(n), fmtKg(n), fmtPesos(n)  -- helpers ya presentes en index.html y kiosk.html
//   Chart (Chart.js UMD, cargado por <script> aparte)
//   go(pagina, id)  -- navegacion opcional; index.html la tiene (clic en una OT del
//     detalle abre su ficha). kiosk.html no la define -- ver _pendFundirIrATrabajo,
//     que revisa que exista antes de llamarla y en kiosk simplemente no navega.

// Permiso transversal 'precios' (ver _ALL_SECCIONES en main.py) -- controla si
// esta sesion puede ver montos en $ en cualquier parte de la app. Vive aca (no
// en index.html) porque este archivo lo carga TAMBIEN kiosk.html, que nunca
// define _AUTH (es una pantalla publica sin login) -- default false para que
// el kiosko, que nunca lo toca, nunca muestre $. index.html lo pone en true/
// false despues de loguearse, segun _AUTH.user.tiene_precios (ver _authInit).
// El backend redacta estos mismos campos igual si alguien llama la API
// directo salteando el frontend -- esto es solo para no ofrecer la opcion en
// la UI de quien no la puede usar.
let _tienePrecios = false;

// Qué día arranca la semana en el calendario mensual (pantalla e impresión) --
// mismo criterio que _tienePrecios: vive acá porque este archivo lo carga
// también kiosk.html, que nunca define _AUTH ni toca esto -- default 'lunes'
// para que el kiosko no cambie. index.html lo pone según la preferencia que
// cada usuario eligió en "Opciones" (ver _opcionesUsuarioAplicar), guardada
// por legajo en este navegador, mismo patrón que ultima_seccion_<legajo>.
let _pendFundirSemanaInicio = 'lunes';
function _pendFundirSetSemanaInicio(v) {
  _pendFundirSemanaInicio = (v === 'domingo') ? 'domingo' : 'lunes';
}
// _CAL_DIAS_SEMANA (abajo) siempre arranca lunes -- rotarla, en vez de
// mantener dos listas, para que agregar un idioma/orden nuevo el día de
// mañana sea un solo lugar.
function _pendFundirDiasSemanaOrdenadas() {
  return _pendFundirSemanaInicio === 'domingo'
    ? [_CAL_DIAS_SEMANA[6], ..._CAL_DIAS_SEMANA.slice(0, 6)]
    : _CAL_DIAS_SEMANA;
}
// getDay() de JS ya da domingo=0 -- short-circuit para ese caso; lunes=0
// pide el corrimiento de siempre.
function _pendFundirOffsetInicio(primerDia) {
  return _pendFundirSemanaInicio === 'domingo' ? primerDia.getDay() : (primerDia.getDay() + 6) % 7;
}

function _pendFundirDiasDelMes(año, mes) {
  const offset = _pendFundirOffsetInicio(new Date(año, mes, 1));
  const ultimoDia = new Date(año, mes + 1, 0).getDate();
  const cantidad = Math.ceil((offset + ultimoDia) / 7) * 7;
  return Array.from({ length: cantidad }, (_, i) => new Date(año, mes, 1 - offset + i));
}

// 'piezas' | 'kg' | 'pesos' -- que unidad muestran las barras/tooltip/subtitulo.
// El nombre viejo (_pendFundirKgMode, booleano) se reemplaza por este modo de 3
// estados; pesos_pendientes viene de la misma resolucion de precio que usa
// /api/dashboard/pendiente_fundir/sin_precio (ver ese endpoint en main.py).
let _pendFundirModo = 'piezas';
let _pendFundirData   = null;
let _pendFundirIds    = null;   // {canvasId, subtitleId}
let _pendFundirCharts = {};     // {canvasId: Chart}
// Ultimo "meses" con el que se pidieron los datos -- lo usan el calendario y el
// drill-down de OTs para no depender de un S.dashMeses global que kiosk.html no
// tiene (index.html sigue siendo quien decide el valor, via el 3er arg de
// _renderPendienteFundirChart).
let _pendFundirMeses = 6;

function _pendFundirQS(extra) { return new URLSearchParams(extra).toString(); }

// index.html define _esc() pero kiosk.html no -- este módulo es compartido
// (ver cabecera del archivo), así que no puede depender de algo que solo
// existe en uno de los dos. Mini escape propio, solo para meter el nombre
// de un feriado (texto de una API externa) dentro de un atributo HTML.
function _pendFundirEsc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

// Orden fijo pedido para agrupar materiales visualmente (no alfabetico ni por
// cantidad) -- cada sub-lista es un grupo con su propia llave y su kg total.
// Los materiales que no figuran acá van al final, en su orden normal. Movido
// acá arriba (antes vivía más abajo, cerca de _ordenarPorGrupos) porque
// _agruparPorMaterial y sus funciones de estilo la necesitan al cargar el
// script, no solo en tiempo de ejecución.
// '3/5' y '2/1' son códigos compuestos reales (ver "códdeagregados" en
// Trabajos, junto con otros como '1/3'/'3/4'/'5/6' que no están pedidos acá
// todavía) -- confirmado con el usuario: '3/5' va con el grupo del '5' y
// '2/1' con el del '2' (fijo, no flexible como '1/2' -- ver _MATERIAL_FLEXIBLE).
const _PEND_FUNDIR_GRUPOS = [
  ['5', '1', '3', '7', '3/5'],
  ['2', '1/2', '2/1'],
  ['10', '12', '13', '8'],
];

// Color por letra de estado de Trabajo -- mismos colores que "Cargar moldeo"
// (_moldeoColorEstado / _COLOR_INICIAL, _COLOR_PROGRAMADO, _COLOR_FUNDIDO,
// más abajo) para I/P/O/C/F, así una OT se ve con el mismo color en
// Trabajos, Cargar moldeo, las tablas de Vencidos/Próximos y acá (el
// detalle de OTs del calendario de Pendiente de fundir) en vez de inventar
// una paleta aparte en cada lugar. O y C se pintan como P porque "Cargar
// moldeo" ya los trata como el mismo estado operativo (ver
// _moldeoTraerRosterOTs en index.html) -- la letra en sí sigue
// distinguiendo cuál es. Vive acá (no en index.html) porque kiosk.html
// también la necesita.
const _OT_COLOR_LETRA = {
  A:'#e53935', a:'#e53935',
  R:'#f9a825',
  Y:'#c0ca33',
  M:'#9e9d24',
  L:'#7cb342',
  K:'#43a047', k:'#43a047',
  D:'#00897b', d:'#00897b',
  T:'#3949ab',
  B:'#8e24aa',
  I:'#9575cd',
  P:'#42a5f5', O:'#42a5f5', C:'#42a5f5',
  F:'#ffa726',
};

// Batiplane SIEMPRE esta incluido (no es un filtro) -- su volumen se resalta
// con un color mas oscuro dentro de cada barra/celda en vez de esconderse,
// asi ninguna OT pendiente de fundir queda fuera de la vista por defecto.
const _COLOR_PROGRAMADO           = '#42a5f5bb';
const _COLOR_PROGRAMADO_PRINT     = '#42a5f5';
const _COLOR_INICIAL              = '#9575cdbb';
const _COLOR_INICIAL_PRINT        = '#7e57c2';
const _COLOR_INICIAL_BATIPLANE       = '#5e35b1';
const _COLOR_INICIAL_BATIPLANE_PRINT = '#4527a0';
const _COLOR_PROGRAMADO_BATIPLANE       = '#00897b';
const _COLOR_PROGRAMADO_BATIPLANE_PRINT = '#00695c';
const _COLOR_FUNDIDO               = '#ffa726bb';
const _COLOR_FUNDIDO_PRINT         = '#ffa726';
const _COLOR_FUNDIDO_BATIPLANE       = '#e65100';
const _COLOR_FUNDIDO_BATIPLANE_PRINT = '#bf360c';
const _COLOR_ENTREGADO_PRINT = '#2e7d32';
const _COLOR_ENTREGADO_BATIPLANE_PRINT = '#1b5e20';

const _PEND_FUNDIR_LEYENDA_BATIPLANE_HTML = `
  <div style="display:flex;align-items:center;gap:10px;font-size:10px;color:var(--muted);margin:2px 0 8px">
    <span style="display:inline-flex;align-items:center;gap:4px">
      <span style="width:9px;height:9px;border-radius:2px;background:${_COLOR_INICIAL_BATIPLANE};display:inline-block;flex-shrink:0"></span>
      <span style="width:9px;height:9px;border-radius:2px;background:${_COLOR_PROGRAMADO_BATIPLANE};display:inline-block;flex-shrink:0"></span>
      <span style="width:9px;height:9px;border-radius:2px;background:${_COLOR_FUNDIDO_BATIPLANE};display:inline-block;flex-shrink:0"></span>
      Batiplane (color más oscuro, dentro de cada barra)
    </span>
  </div>`;

async function _renderPendienteFundirChart(canvasId, subtitleId, meses, mantenerCalendario = false) {
  const canvas = $id(canvasId);
  if (!canvas) return;
  const m = Number(meses ?? _pendFundirMeses);
  _pendFundirMeses = m;
  let data;
  try { data = await api('/api/dashboard/pendiente_fundir?' + _pendFundirQS({ meses: m })); }
  catch (e) { return; }
  if ($id(canvasId) !== canvas) return;
  _pendFundirData = data;
  _pendFundirIds  = { canvasId, subtitleId };
  if (!mantenerCalendario) _pendFundirCalMode = false;
  _pendFundirInvalidarPeriodo();
  _pendFundirColadasRealesCache = {};
  _pendFundirColadasRealesPromesas = {};
  _drawPendienteFundirChart(canvasId, subtitleId, data);
  if (_pendFundirCalMode) await _pendFundirMostrarCalendario();
}

function _pendFundirModos() {
  return _tienePrecios ? ['piezas', 'kg', 'pesos'] : ['piezas', 'kg'];
}

// Corrige un modo leido de una config guardada (kiosko) que pueda venir en
// 'pesos' de antes de que esa opcion se sacara del selector -- una config
// vieja no se reescribe sola. Sin esto, el kiosko (que nunca tiene el
// permiso 'precios') intentaria dibujar en $ con datos ya redactados en None
// por el backend, mostrando un grafico vacio en vez de caer a piezas.
function _modoSeguro(modo) {
  return (modo === 'pesos' && !_tienePrecios) ? 'piezas' : modo;
}

function _ciclarPendFundirModo() {
  const modos = _pendFundirModos();
  const i = modos.indexOf(_pendFundirModo);
  _pendFundirModo = modos[(i + 1) % modos.length];
  if (_pendFundirData && _pendFundirIds) {
    _drawPendienteFundirChart(_pendFundirIds.canvasId, _pendFundirIds.subtitleId, _pendFundirData);
  }
}

// ── Modo calendario: mismo Programado/Fundido, pero agregado por fecha de
// entrega (sumando todos los materiales) en vez de por material -- responde
// "cuanto vence cada dia" en lugar de "cuanto pendiente hay por material".
let _pendFundirCalMode   = false;
let _pendFundirCalData   = null;  // {meses, dias, sin_fecha, entregadas}
let _pendFundirCalCursor = null;  // Date (dia 1 del mes mostrado)
let _pendFundirCalPeticion = null;

function _pendFundirCalId(canvasId) { return canvasId.replace('chart-', 'cal-'); }
function _fechaISO(d) { return d.getFullYear() + '-' + String(d.getMonth() + 1).padStart(2, '0') + '-' + String(d.getDate()).padStart(2, '0'); }
function _mesDeHoy() { const d = new Date(); d.setDate(1); d.setHours(0, 0, 0, 0); return d; }

async function _pendFundirCargarCalendario(meses) {
  const [calendario] = await Promise.all([
    api('/api/dashboard/pendiente_fundir/calendario?' + _pendFundirQS({ meses, incluir_entregadas: true })),
    _pendFundirCargarConfiguracionAlertas().catch(() => {}),
  ]);
  return { ...calendario, meses };
}

function _pendFundirInvalidarPeriodo() {
  _pendFundirCalData = null;
  _pendFundirCalPeticion = null;
  _pendFundirSecuenciaColadas = null;
  _pendFundirSecuenciaColadasPromesa = null;
}

function _pendFundirCambiarMeses(meses) {
  if (_pendFundirMeses === meses) return;
  _pendFundirMeses = meses;
  _pendFundirInvalidarPeriodo();
  if (_pendFundirCalMode) return _pendFundirMostrarCalendario();
}

async function _pendFundirMostrarCalendario() {
  const canvasId = _pendFundirIds?.canvasId;
  const calBox = canvasId && $id(_pendFundirCalId(canvasId));
  if (!calBox) return;
  if (!_pendFundirCalCursor) _pendFundirCalCursor = _mesDeHoy();
  if (!_pendFundirCalData) {
    calBox.innerHTML = '<div class="empty">Cargando&#8230;</div>';
    const peticion = _pendFundirCalPeticion ||= _pendFundirCargarCalendario(_pendFundirMeses);
    try {
      const data = await peticion;
      if (_pendFundirCalPeticion !== peticion) return;
      _pendFundirCalData = data;
    } catch (e) {
      if (_pendFundirCalPeticion === peticion) calBox.innerHTML = '<div class="empty">No se pudo cargar</div>';
      return;
    } finally {
      if (_pendFundirCalPeticion === peticion) _pendFundirCalPeticion = null;
    }
  }
  if (_pendFundirCalMode && $id(_pendFundirCalId(canvasId)) === calBox) _renderPendFundirCalendario(canvasId);
}

async function _togglePendFundirCal() {
  if (!_pendFundirIds) return;
  _pendFundirCalMode = !_pendFundirCalMode;
  const { canvasId } = _pendFundirIds;
  const chartBox = $id(canvasId)?.closest('.chart-box');
  const calBox = $id(_pendFundirCalId(canvasId));
  const card = chartBox?.closest('.card');
  const kgBtn = card?.querySelector('#pend-fundir-kg-btn');
  const acciones = card?.querySelector('.pend-fundir-acciones');
  const calBtn = card?.querySelector('#pend-fundir-cal-btn');

  if (chartBox) chartBox.style.display = _pendFundirCalMode ? 'none' : '';
  if (calBox) calBox.style.display = _pendFundirCalMode ? '' : 'none';
  if (kgBtn) kgBtn.style.display = _pendFundirCalMode ? 'none' : '';
  if (acciones) acciones.style.display = _pendFundirCalMode ? 'none' : '';
  if (calBtn) calBtn.textContent = _pendFundirCalMode ? '📊 Volver al gráfico' : '📅 Modo calendario';

  if (_pendFundirCalMode) await _pendFundirMostrarCalendario();
}

let _pendFundirCalVista = 'mes'; // 'mes' | 'año'

function _pendFundirCalCambiarPeriodo(delta) {
  if (_pendFundirCalVista === 'año') _pendFundirCalCursor.setFullYear(_pendFundirCalCursor.getFullYear() + delta);
  else _pendFundirCalCursor.setMonth(_pendFundirCalCursor.getMonth() + delta);
  if (_pendFundirIds) _renderPendFundirCalendario(_pendFundirIds.canvasId);
}

function _pendFundirCalCambiarVista(vista) {
  _pendFundirCalVista = vista;
  if (_pendFundirIds) _renderPendFundirCalendario(_pendFundirIds.canvasId);
}

// 'sugerido' (default, el comportamiento de siempre): las OT se muestran en
// el día que la secuencia de coladas sugeridas las toma para fundir (con los
// tags Preparación/Sugerido: colada), no en su fecha de entrega real.
// 'vencimiento': cada OT se muestra en su fecha prevista de entrega.
let _pendFundirCalModo = 'sugerido'; // 'sugerido' | 'vencimiento'

function _pendFundirCalCambiarModo(modo) {
  if (_pendFundirCalModo === modo) return;
  _pendFundirCalModo = modo;
  if (_pendFundirIds) _renderPendFundirCalendario(_pendFundirIds.canvasId);
}

function _pendFundirCalIrAMes(mesIdx) {
  _pendFundirCalCursor.setMonth(mesIdx);
  _pendFundirCalVista = 'mes';
  if (_pendFundirIds) _renderPendFundirCalendario(_pendFundirIds.canvasId);
}

const _CAL_DIAS_SEMANA = ['Lun', 'Mar', 'Mié', 'Jue', 'Vie', 'Sáb', 'Dom'];
const _CAL_MESES = ['Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio', 'Julio',
  'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre'];

function _pendFundirCalVistaBtnsHtml() {
  const activo = 'background:var(--accent-dim);color:var(--accent)';
  return `<span style="display:inline-flex;border:1px solid var(--border);border-radius:5px;overflow:hidden;margin-left:10px">
    <button class="page-btn" style="border:none;border-radius:0;padding:3px 10px;${_pendFundirCalVista === 'mes' ? activo : ''}" onclick="_pendFundirCalCambiarVista('mes')">Mes</button>
    <button class="page-btn" style="border:none;border-radius:0;padding:3px 10px;${_pendFundirCalVista === 'año' ? activo : ''}" onclick="_pendFundirCalCambiarVista('año')">A&ntilde;o</button>
  </span>`;
}

function _pendFundirCalModoBtnsHtml() {
  const activo = 'background:var(--accent-dim);color:var(--accent)';
  return `<span style="display:inline-flex;border:1px solid var(--border);border-radius:5px;overflow:hidden;margin-left:10px">
    <button class="page-btn" style="border:none;border-radius:0;padding:3px 10px;${_pendFundirCalModo === 'sugerido' ? activo : ''}" onclick="_pendFundirCalCambiarModo('sugerido')" title="Las OT se muestran en el día que la secuencia de coladas sugeridas las toma para fundir">Sugerido para fundir</button>
    <button class="page-btn" style="border:none;border-radius:0;padding:3px 10px;${_pendFundirCalModo === 'vencimiento' ? activo : ''}" onclick="_pendFundirCalCambiarModo('vencimiento')" title="Cada OT se muestra en su propia fecha de entrega">Por vencimiento</button>
  </span>`;
}

function _pendFundirCalImprimirBtnHtml() {
  return `<button class="page-btn" style="padding:3px 10px;margin-left:10px" onclick="_imprimirPendFundirCalendario()">&#128438; Imprimir</button>`;
}

function _pendFundirCalSinFechaHtml() {
  const sf = _pendFundirCalData.sin_fecha;
  if (!sf) return '';
  const segmentos = [
    [sf.inicial, 'iniciales'],
    [sf.programado, 'programadas'],
  ];
  if (_pendFundirCalModo === 'vencimiento') segmentos.push([sf.fundido, 'fundidas'], [sf.entregado, 'entregadas']);
  const resumen = segmentos.filter(([seg]) => seg?.ots)
    .map(([seg, estado]) => fmt(seg.ots) + ' OT ' + estado + ' (' + fmtKg(seg.kg_pendientes) + ')')
    .join(' &middot; ');
  if (!resumen) return '';
  return `<div style="font-size:11px;color:var(--muted);margin-top:10px">
      &#9888; Sin fecha de entrega cargada: ${resumen}
    </div>`;
}

// Última colada real (Ajuste de Composición) -- null = todavía no se pidió
// esta visita a la pantalla (se resetea junto con _pendFundirCalData en
// _renderPendienteFundirChart, mismo motivo de siempre: que el kiosk no se
// quede con un dato de hace días). {} (objeto con todo en null) una vez que
// se pidió y no hay dato (Ajuste no tiene credenciales o no contestó) -- para
// no reintentar en cada re-render de la MISMA visita.
async function _pendFundirCargarColadaSugerida() {
  try { return await api('/api/fundicion/proxima_colada_sugerida') || {}; }
  catch (e) { return {}; }
}

// Próximo ciclo (preparación + colada) después de una fecha de colada dada --
// mismo criterio que calcula el backend para la primera colada sugerida (ver
// get_proxima_colada_sugerida en main.py), iterado acá para el resto de la
// secuencia: cada colada necesita su propio día de preparación antes (no se
// solapan, confirmado con el usuario), así que dos coladas nunca quedan en
// días hábiles consecutivos.
function _pendFundirProximoCiclo(fechaColadaAnterior) {
  const [y, m, d] = fechaColadaAnterior.split('-').map(Number);
  const prep = _pendFundirProximoHabil(_fechaISO(new Date(y, m - 1, d + 1)));
  const [py, pm, pd] = prep.split('-').map(Number);
  const colada = _pendFundirProximoHabil(_fechaISO(new Date(py, pm - 1, pd + 1)));
  return { prep, colada };
}

// Secuencia completa de coladas sugeridas (pedido explícito del usuario): se
// arma sobre la MISMA resolución por horno que ya hace _agruparPorMaterial
// para la vista "por materiales" de Vencidos/Próximos (divisiones de
// ~_pendFundirHornoKgValor() kg de UN material cada una, nodulares en un
// horno y grises en otro, ver _PEND_FUNDIR_GRUPOS) -- pero NO se reparte por
// posición en la lista plana de esa vista (ordenada por fecha más urgente
// MEZCLANDO grupos): confirmado con el usuario, "son 3 hornos distintos en
// 1 mismo día de colada", así que acá se separa en una cola por grupo (gi) y
// cada día toma hasta 3 franjas, priorizando SIEMPRE un grupo que todavía no
// aportó nada ese día (hornos distintos mientras alcance). Si en ese momento
// hay menos de 3 grupos con algo pendiente, el día se completa repitiendo el
// grupo que quede (confirmado con el usuario: "puede repetir el mismo
// grupo, osea hacer 3 hornos del grupo 5") en vez de quedar corto. Se repite
// (con su propio día de preparación) hasta vaciar las 3 colas enteras. null
// = todavía no se pidió esta visita; [] una vez pedido si no hay colada
// sugerida o no hay nada pendiente.
let _pendFundirSecuenciaColadas = null;
// Promesa en vuelo del fetch de arriba -- evita pedirlo dos veces si
// _renderPendFundirCalendario se re-entra (otro disparador, p.ej. cambiar de
// mes) antes de que la primera resuelva. Ver _pendFundirAsegurarSecuenciaColadas.
let _pendFundirSecuenciaColadasPromesa = null;
function _pendFundirAsegurarSecuenciaColadas() {
  if (_pendFundirSecuenciaColadas !== null) return Promise.resolve(_pendFundirSecuenciaColadas);
  if (!_pendFundirSecuenciaColadasPromesa) {
    const peticion = _pendFundirCargarSecuenciaColadas(_pendFundirMeses).then(d => {
      if (_pendFundirSecuenciaColadasPromesa === peticion) {
        _pendFundirSecuenciaColadas = d;
        _pendFundirSecuenciaColadasPromesa = null;
      }
      return d;
    });
    _pendFundirSecuenciaColadasPromesa = peticion;
  }
  return _pendFundirSecuenciaColadasPromesa;
}
async function _pendFundirCargarSecuenciaColadas(meses) {
  const sugerida = await _pendFundirCargarColadaSugerida();
  if (!sugerida.dia_colada_sugerido) return [];
  let vencidos, proximos;
  try {
    [vencidos, proximos] = await Promise.all([
      api('/api/dashboard/vencidos?' + _pendFundirQS({ meses })),
      api('/api/dashboard/proximos'),
    ]);
  } catch (e) { return []; }
  // Una OT en estado Fundido ('F') ya pasó por el horno -- si todavía queda
  // kg "pendiente" en su fila (cantidadpedida - hecho > 0) no es que falte
  // fundir más de ESA OT: es el patrón de Access de OT origen/reemplazo (ver
  // docs del dominio) -- el resto ya tiene (o va a tener) su propia OT de
  // reemplazo, que aparece acá con SU PROPIO estado (Inicial/Programado) y
  // su propio kg. Contar la Fundido de nuevo duplicaría ese kg en la
  // secuencia sugerida -- pedido explícito del usuario ("no quiero que
  // aparezcan las OT fundidas" en este modo). No se toca `rows` de ningún
  // otro lugar (p.ej. la vista "por materiales" de Vencidos/Próximos en
  // index.html) -- esto es solo el insumo de ESTA secuencia.
  //
  // Pero excluir solo 'F' no alcanza: a diferencia del calendario normal
  // (_FILTRO_OT_ACTIVA_CALENDARIO en main.py, que solo deja pasar
  // I/P/O/C/F), Vencidos/Próximos no filtra por estadotrabajo de la OT --
  // "last_ot" en _PROXIMOS_SELECT toma la OT de mayor id del ítem sea cual
  // sea su estado, y el filtro de ítem (tot_entregada=0) no lo nota si la
  // entrega quedó asentada como remito sin control. Resultado real
  // encontrado: OTs en 'R' (Remito s/Ctrl) y 'L' (Listo p/Entregar) --ya
  // fundidas y despachadas o a punto, nada que fundir-- se filtraban igual
  // que una OT viva y terminaban sugeridas para fundir, con "pendientes"
  // calculado sobre producción/rechazo en 0 (nunca se cargaron para ese
  // remito informal) como si fuera la cantidad pedida entera. Por eso la
  // lista blanca explícita (I/P/O/C), no una exclusión de F sola.
  const _PRE_FUNDICION = new Set(['I', 'P', 'O', 'C']);
  const rows = [...(vencidos || []), ...(proximos || [])].filter(r => _PRE_FUNDICION.has(r.ot_estado_cod));
  const { filas, grupos } = _agruparPorMaterial(rows, 'vencidos');
  // grupos[].filas es la CANTIDAD de filas de esa división (no el array) --
  // las filas en sí son un tramo del array plano `filas`, desde `inicio`.
  const gruposConPartes = grupos.map(g => ({ ...g, partes: filas.slice(g.inicio, g.inicio + g.filas) }));

  // Cola por horno (grupo de material) -- conserva el orden cronológico que
  // _agruparPorMaterial ya le dio a las divisiones DENTRO de cada grupo
  // (division 0, 1, 2... de ese grupo, en ese orden).
  const colaPorGrupo = new Map();
  for (const g of gruposConPartes) {
    if (!colaPorGrupo.has(g.gi)) colaPorGrupo.set(g.gi, []);
    colaPorGrupo.get(g.gi).push(g);
  }

  const secuencia = [];
  let fechaPrep = sugerida.dia_preparacion;
  let fechaColada = sugerida.dia_colada_sugerido;
  while ([...colaPorGrupo.values()].some(cola => cola.length)) {
    // Hasta 3 franjas por día. Una división "completa" (>= _PEND_FUNDIR_UMBRAL_FRANJA
    // de _pendFundirHornoKgValor()) pesa más que ser de un horno distinto --
    // pedido explícito del usuario ("lo ideal sería que los 3 grupos tengan
    // al menos 950kg cada uno"): la ÚLTIMA división de un grupo casi agotado
    // puede ser chica (es lo único que le queda, _partirEnDivisiones no la
    // rellena con nada), y antes se usaba igual solo por ser de un horno
    // nuevo, dejando el día corto mientras otro horno ya usado ese día
    // todavía tenía una división llena esperando. Orden de preferencia: 1)
    // horno nuevo con franja completa (la más urgente de esos), 2) horno
    // repetido con franja completa (ídem) -- hasta acá, diversidad gana. Si
    // NINGUNA franja completa queda disponible (ni nueva ni repetida, pedido
    // explícito del usuario tras ver días que seguían quedando cortos: "3)
    // horno nuevo chico" elegía por urgencia un chico mientras un repetido
    // más grande esperaba sin usarse), se elige la MÁS GRANDE entre todas
    // las que queden -- nueva o repetida, ya da igual, lo que importa en ese
    // punto es no desperdiciar capacidad. Una franja chica que no entra ni
    // ahí queda en su cola para otro día (eventualmente se usa, no se
    // pierde).
    const divisiones = [];
    const usadosHoy = new Set();
    const umbralKg = _pendFundirHornoKgValor() * _PEND_FUNDIR_UMBRAL_FRANJA;
    while (divisiones.length < 3) {
      const nuevos = [...colaPorGrupo.entries()].filter(([gi, cola]) => cola.length && !usadosHoy.has(gi));
      const repetidos = [...colaPorGrupo.entries()].filter(([gi, cola]) => cola.length && usadosHoy.has(gi));
      const masUrgente = (lista) => {
        if (!lista.length) return null;
        return lista.reduce((mejor, c) => (!mejor || c[1][0].urg < mejor[1][0].urg) ? c : mejor, null);
      };
      const masGrande = (lista) => {
        if (!lista.length) return null;
        return lista.reduce((mejor, c) => (!mejor || c[1][0].kg > mejor[1][0].kg) ? c : mejor, null);
      };
      const candidato =
        masUrgente(nuevos.filter(([, cola]) => cola[0].kg >= umbralKg)) ||
        masUrgente(repetidos.filter(([, cola]) => cola[0].kg >= umbralKg)) ||
        masGrande([...nuevos, ...repetidos]);
      if (!candidato) break;
      const [gi, cola] = candidato;
      divisiones.push(cola.shift());
      usadosHoy.add(gi);
    }
    secuencia.push({ fechaPrep, fechaColada, divisiones });
    const siguiente = _pendFundirProximoCiclo(fechaColada);
    fechaPrep = siguiente.prep;
    fechaColada = siguiente.colada;
  }
  return secuencia;
}

// Coladas reales por rango visible -- undefined = todavía
// no se pidió, {fecha: [...]} una vez resuelto (puede ser {} si no hubo
// ninguna, pero ya no es undefined). Ver _pendFundirAsegurarColadasReales
// para la promesa en vuelo (mismo motivo que _pendFundirSecuenciaColadasPromesa).
let _pendFundirColadasRealesCache = {};
let _pendFundirColadasRealesPromesas = {}; // rango -> promesa en vuelo
async function _pendFundirCargarColadasReales(desde, hasta) {
  try { return await api('/api/fundicion/coladas_reales?' + _pendFundirQS({ desde, hasta })); }
  catch (e) { return {}; }
}
function _pendFundirAsegurarColadasReales(desde, hasta) {
  const claveMes = desde + '/' + hasta;
  if (_pendFundirColadasRealesCache[claveMes] !== undefined) return Promise.resolve(_pendFundirColadasRealesCache[claveMes]);
  if (!_pendFundirColadasRealesPromesas[claveMes]) {
    _pendFundirColadasRealesPromesas[claveMes] = _pendFundirCargarColadasReales(desde, hasta).then(d => {
      _pendFundirColadasRealesCache[claveMes] = d;
      delete _pendFundirColadasRealesPromesas[claveMes];
      return d;
    });
  }
  return _pendFundirColadasRealesPromesas[claveMes];
}

// Pinta la grilla real solo cuando TODO lo que necesita ya está resuelto --
// pedido explícito del usuario ("quiero que primero calcule todo y luego
// muestre la información"): antes se pintaba de entrada con lo que hubiera
// en cache en ese instante (secuencia sugerida null -> se trataba como [],
// coladas reales del mes todavía sin pedir -> {}, feriados del año sin
// cargar -> fechas sin clasificar) y se volvía a pintar cuando cada fetch
// resolvía -- con la columna de fundiciones necesarias y los tags "Sugerido:
// colada" calculados a partir de la secuencia, ese primer pintado mostraba
// números equivocados (0, sin tags) por un instante que después saltaban a
// los reales. Ahora, si falta algo, se muestra "Cargando" y se espera TODO
// (Promise.all) antes de pintar -- una sola vez, con el resultado final.
function _renderPendFundirCalendario(canvasId) {
  const el = $id(_pendFundirCalId(canvasId));
  if (!el || !_pendFundirCalData) return;
  const esAnual = _pendFundirCalVista === 'año';
  const año = _pendFundirCalCursor.getFullYear(), mes = _pendFundirCalCursor.getMonth();
  const diasVisibles = esAnual ? [] : _pendFundirDiasDelMes(año, mes);

  // Feriados del año de "hoy" (+1, por si el plan semanal de
  // _pendFundirSimularSemanas cruza fin de año) Y del año que se está
  // mostrando (+1, por si fin de diciembre corre producción a enero) --
  // antes esto vivía solo en la vista mensual, así que la vista anual (la
  // que tiene configurada la Presentación/kiosk) nunca llegaba a cargarlo:
  // la columna de fundiciones necesarias quedaba calculando días hábiles sin
  // descontar feriados/puentes para siempre, dando un número distinto al de
  // la pestaña de Trabajos (que entra en vista mensual al menos una vez).
  const añoHoy = new Date().getFullYear();
  const añosFeriados = new Set([añoHoy, añoHoy + 1, año, año + 1, ...diasVisibles.map(fecha => fecha.getFullYear())]);
  const faltanFeriados = [...añosFeriados].filter(a => !_pendFundirFeriadosCache[a]);
  const faltaSecuencia = _pendFundirCalModo === 'sugerido' && _pendFundirSecuenciaColadas === null;
  // Coladas reales: solo las usa la vista mensual (badge "N colada(s) real(es)"
  // en el día) -- la anual no las muestra, así que no hay nada que esperar ahí.
  const desde = esAnual ? '' : _fechaISO(diasVisibles[0]);
  const hasta = esAnual ? '' : _fechaISO(diasVisibles.at(-1));
  const faltanColadasReales = !esAnual && _pendFundirColadasRealesCache[desde + '/' + hasta] === undefined;

  if (faltanFeriados.length || faltaSecuencia || faltanColadasReales) {
    el.innerHTML = '<div class="empty">Cargando&#8230;</div>';
    const tareas = faltanFeriados.map(a => _pendFundirAsegurarFeriados(a));
    if (faltaSecuencia) tareas.push(_pendFundirAsegurarSecuenciaColadas());
    if (faltanColadasReales) {
      tareas.push(_pendFundirAsegurarColadasReales(desde, hasta));
    }
    Promise.all(tareas).then(() => { if (_pendFundirIds) _renderPendFundirCalendario(_pendFundirIds.canvasId); });
    return;
  }

  if (esAnual) _renderPendFundirCalendarioAnual(el);
  else _renderPendFundirCalendarioMensual(el);
}

// Un segmento (programado/fundido, de un dia o ya sumado por semana/mes) en
// badges: resto + Batiplane en color mas oscuro cuando corresponde, uno solo
// si no hay Batiplane ese periodo -- misma regla en dia, semana y mes.
// seg: {ots, kg, batOts, batKg}
function _pendFundirCalBadgeHtml(seg, clase, titulo, unidad = 'OT', fechas) {
  if (!seg?.ots) return '';
  const badge = (ots, kg, claseBadge, tituloBadge, vencidas, sinPeso) => {
    if (ots <= 0) return '';
    const marca = vencidas > 0 ? ' cal-tag-vencido' : '';
    const aviso = marca ? ' · Incluye OT vencidas' : '';
    const marcaSinPeso = sinPeso > 0 ? ' cal-tag-sin-peso' : '';
    const avisoSinPeso = marcaSinPeso ? ' · ' + fmt(sinPeso) + ' OT sin peso cargado' : '';
    const campo = clase === 'cal-ini' ? 'inicial' : 'programado';
    const batiplane = claseBadge.endsWith('-bat');
    const alerta = _pendFundirAlertaVencida(vencidas, fechas, tituloBadge, { campo, batiplane });
    return `<div class="cal-badge ${claseBadge}${marca}${marcaSinPeso}" title="${tituloBadge}${aviso}${avisoSinPeso}">${fmt(ots)} ${unidad} &middot; ${fmtKg(kg)}${alerta}</div>`;
  };
  const vencidasBat = seg.batVencidas || 0;
  const sinPesoBat = seg.batSinPeso || 0;
  return badge(seg.ots - seg.batOts, seg.kg - seg.batKg, clase, titulo,
    (seg.vencidas || 0) - vencidasBat, (seg.sinPeso || 0) - sinPesoBat)
    + badge(seg.batOts, seg.batKg, clase + '-bat', titulo + ' (Batiplane)', vencidasBat, sinPesoBat);
}
// Normaliza la forma cruda que trae la API ({ots, kg_pendientes, batiplane:{ots,kg_pendientes}})
// a la forma acumulable {ots, kg, batOts, batKg} que usan las sumas por semana/mes.
function _pendFundirCalNormSeg(seg) {
  return {
    ots: (seg && seg.ots) || 0, kg: (seg && seg.kg_pendientes) || 0,
    batOts: (seg && seg.batiplane && seg.batiplane.ots) || 0,
    batKg: (seg && seg.batiplane && seg.batiplane.kg_pendientes) || 0,
    vencidas: seg?.vencidas || 0, batVencidas: seg?.batiplane?.vencidas || 0,
    sinPeso: seg?.ots_sin_peso || 0, batSinPeso: seg?.batiplane?.ots_sin_peso || 0,
  };
}

// Fin de semana/feriado/puente por fecha, cacheado por año completo (ver
// /api/calendario/dias). null mientras se está cargando ese año; si falla,
// queda sin clasificar (el calendario sigue funcionando, solo sin pintar
// fines de semana/feriados).
let _pendFundirFeriadosCache = {}; // año -> {fecha: 'habil'|'finde'|'feriado'|'puente'}

async function _pendFundirAsegurarFeriados(año, onListo) {
  if (_pendFundirFeriadosCache[año]) return _pendFundirFeriadosCache[año];
  try {
    const data = await api('/api/calendario/dias?' + _pendFundirQS({ desde: año + '-01-01', hasta: año + '-12-31' }));
    _pendFundirFeriadosCache[año] = data;
    if (onListo) onListo();
    return data;
  } catch (e) { return null; }
}

function _pendFundirClaseDia(tipo) {
  return tipo === 'finde' || tipo === 'feriado' ? ' cal-num-nolaborable' : tipo === 'puente' ? ' cal-num-puente' : '';
}

// 'habil' si no hay datos todavía para ese año -- nunca bloquea el render
// por una clasificación que no llegó, aunque pueda tardar en corregirse
// cuando sí llegue (ver _pendFundirAsegurarFeriados -> onListo, que fuerza
// un segundo render).
function _pendFundirEsHabil(fechaStr) {
  const feriados = _pendFundirFeriadosCache[parseInt(fechaStr.slice(0, 4), 10)];
  if (!feriados) return true;
  const tipo = feriados[fechaStr] && feriados[fechaStr].tipo;
  return tipo !== 'feriado' && tipo !== 'puente' && tipo !== 'finde';
}

// No se puede fundir un día no laborable -- lo que estaba previsto para ese
// día (feriado, fin de semana o puente) se muestra en el próximo día hábil,
// pedido explícito del usuario (si no, el calendario mostraría producción
// "programada" para un día en que el taller no abre). Tampoco se puede
// fundir en el pasado: una fecha vencida (de cualquier antigüedad) arranca
// corriéndose a HOY -- pedido explícito del usuario ("las vencidas deberían
// aparecer en los próximos días hábiles, moviéndolas hacia adelante para
// tenerlas a vista") -- y desde ahí sigue el mismo criterio de día hábil.
// Esto también es lo que hace que _pendFundirKgPorFechaYVencido ya no
// necesite sumar "vencido" aparte: al estar agrupado por esta misma fecha
// efectiva, ese kg ya cae directo en el bucket de hoy (o el próximo día
// hábil), ni un día antes ni un día después.
function _pendFundirProximoHabil(fechaStr) {
  const hoyStr = _fechaISO(new Date());
  let f = fechaStr < hoyStr ? hoyStr : fechaStr;
  for (let i = 0; i < 14 && !_pendFundirEsHabil(f); i++) {
    const [y, m, d] = f.split('-').map(Number);
    f = _fechaISO(new Date(y, m - 1, d + 1));
  }
  return f;
}

// Inverso de _pendFundirProximoHabil: qué fechas literales corrieron SU
// producción a `fechaEfectiva` (ella misma, si es hábil, más los días no
// laborables inmediatamente anteriores) -- para que al tocar una celda del
// calendario el detalle traiga también las OT de esos días, no solo las de
// la fecha literal de la celda.
function _pendFundirFechasQueMapeanA(fechaEfectiva) {
  const fechas = [fechaEfectiva];
  let f = fechaEfectiva;
  for (let i = 0; i < 14; i++) {
    const [y, m, d] = f.split('-').map(Number);
    const anterior = _fechaISO(new Date(y, m - 1, d - 1));
    if (_pendFundirEsHabil(anterior)) break;
    fechas.push(anterior);
    f = anterior;
  }
  // Si esta celda es la que absorbe lo vencido (el destino de _pendFundirProximoHabil(hoy)),
  // también le corresponden TODAS las fechas pasadas con algo pendiente --
  // a diferencia del corrimiento por no laborable (puro cálculo de
  // calendario), esto depende de qué fechas existen de verdad en los datos
  // cargados, así que se recorren en vez de caminarlas día por día.
  const hoyStr = _fechaISO(new Date());
  if (fechaEfectiva === _pendFundirProximoHabil(hoyStr)) {
    for (const d of (_pendFundirCalData.dias || [])) {
      if (d.fecha < hoyStr && !fechas.includes(d.fecha)) fechas.push(d.fecha);
    }
  }
  return fechas;
}

function _pendFundirSegVacioRaw() {
  return {
    ots: 0, kg_pendientes: 0, vencidas: 0, ots_sin_peso: 0,
    batiplane: { ots: 0, kg_pendientes: 0, vencidas: 0, ots_sin_peso: 0 },
  };
}
function _pendFundirSumarSegRaw(a, b, vencida) {
  if (!b) return a;
  a.ots += b.ots || 0;
  a.kg_pendientes += b.kg_pendientes || 0;
  a.batiplane.ots += (b.batiplane && b.batiplane.ots) || 0;
  a.batiplane.kg_pendientes += (b.batiplane && b.batiplane.kg_pendientes) || 0;
  a.ots_sin_peso += b.ots_sin_peso || 0;
  a.batiplane.ots_sin_peso += b.batiplane?.ots_sin_peso || 0;
  if (vencida) {
    a.vencidas += b.ots || 0;
    a.batiplane.vencidas += b.batiplane?.ots || 0;
  }
  return a;
}

// Agrupa los días crudos de la API por fecha EFECTIVA (ver _pendFundirProximoHabil)
// en vez de por fecha literal -- dos días que caen en el mismo feriado/fin de
// semana se funden en la misma celda del próximo día hábil. Sin feriados
// cargados todavía para el/los año(s) que toca, usa la fecha literal (se
// corrige solo apenas lleguen, vía el mismo onListo que repinta colores).
// Fundido NO se corre (pedido explícito del usuario: "los fundidos no es
// necesario correrlos") -- ya se fundió en su fecha real, correrlo no
// cambia nada que haya que accionar, a diferencia de Inicial/Programado
// (lo que todavía falta fundir). El campo queda en el objeto (siempre
// vacío) para no romper los lugares que esperan esa forma; quien necesite
// el Fundido real usa _pendFundirFundidoPorFechaLiteral.
function _pendFundirAgruparPorFechaEfectiva(dias, porVencimiento = false) {
  const hoy = _fechaISO(new Date());
  const porFecha = new Map();
  for (const d of (dias || [])) {
    const fecha = porVencimiento ? d.fecha : _pendFundirProximoHabil(d.fecha);
    if (!porFecha.has(fecha)) {
      porFecha.set(fecha, { fecha, inicial: _pendFundirSegVacioRaw(), programado: _pendFundirSegVacioRaw(), fundido: _pendFundirSegVacioRaw() });
    }
    const acc = porFecha.get(fecha);
    const vencida = d.fecha < hoy;
    _pendFundirSumarSegRaw(acc.inicial, d.inicial, vencida);
    _pendFundirSumarSegRaw(acc.programado, d.programado, vencida);
  }
  return porFecha;
}

// Mismo mapeo que _ESTADO_A_CAMPO en el backend (main.py): O/C (Impreso/
// Confirmado) son pre-fundición igual que I/P y cuentan como "programado".
// null = cualquier otro código (incluido F, ya fundido) -- no tiene bolsillo
// de ORIGEN propio en el calendario (ver _pendFundirMovimientosEfectivos,
// que a estos los suma igual del lado del destino, pero nunca resta de
// ningún día).
function _pendFundirCampoDeEstado(cod) {
  if (cod === 'I') return 'inicial';
  if (cod === 'P' || cod === 'O' || cod === 'C') return 'programado';
  return null;
}

// Partes que la secuencia asigna a cada colada, con su fecha de origen.
function _pendFundirMovimientosEfectivos(secuencia) {
  const hoy = _fechaISO(new Date());
  const movs = [];
  for (const ciclo of (secuencia || [])) {
    for (const div of ciclo.divisiones) {
      for (const p of div.partes) {
        const r = p.row;
        const campo = _pendFundirCampoDeEstado(r.ot_estado_cod);
        movs.push({
          otId: r.ot_id, campo, kg: p.kg || 0, sinPeso: p.kg == null, piezas: p.piezas, row: r,
          esBat: String(r.códigocliente || '').toUpperCase() === 'BA3',
          vencida: !!r.fecha_entrega && r.fecha_entrega.slice(0, 10) < hoy,
          fechaOrigen: _pendFundirProximoHabil(r.fecha_entrega),
          fechaDestino: ciclo.fechaColada,
        });
      }
    }
  }
  return movs;
}

function _pendFundirOtIdsClaimedPorSecuencia() {
  return new Set(_pendFundirMovimientosEfectivos(_pendFundirSecuenciaColadas).map(m => m.otId));
}

// Los días de colada muestran solo su carga sugerida. Las restas al saldo de
// origen se calculan aparte para que no modifiquen la carga de otra colada.
function _pendFundirMoverPorFechaEfectiva(porFecha, secuencia) {
  const restadosPorFecha = new Map();
  const coladasPorFecha = new Map();
  for (const m of _pendFundirMovimientosEfectivos(secuencia)) {
    const origen = porFecha.get(m.fechaOrigen)?.[m.campo];
    if (origen) {
      let restados = restadosPorFecha.get(m.fechaOrigen);
      if (!restados) restadosPorFecha.set(m.fechaOrigen, restados = new Set());
      const primeraParte = !restados.has(m.otId);
      const cuenta = primeraParte ? 1 : 0;
      restados.add(m.otId);
      const seg = origen.batiplane;
      const restoOts = Math.max(0, origen.ots - seg.ots - (m.esBat ? 0 : cuenta));
      const restoKg = Math.max(0, origen.kg_pendientes - seg.kg_pendientes - (m.esBat ? 0 : m.kg));
      if (m.esBat) {
        seg.ots = Math.max(0, seg.ots - cuenta);
        seg.kg_pendientes = Math.max(0, seg.kg_pendientes - m.kg);
      }
      for (const [campo, aplica] of [['vencidas', m.vencida], ['ots_sin_peso', m.sinPeso]]) {
        const descuento = aplica ? cuenta : 0;
        const resto = Math.min(restoOts, Math.max(0, origen[campo] - seg[campo] - (m.esBat ? 0 : descuento)));
        seg[campo] = Math.min(seg.ots, Math.max(0, seg[campo] - (m.esBat ? descuento : 0)));
        origen[campo] = resto + seg[campo];
      }
      origen.ots = restoOts + seg.ots;
      origen.kg_pendientes = restoKg + seg.kg_pendientes;
    }

    if (!coladasPorFecha.has(m.fechaDestino)) {
      coladasPorFecha.set(m.fechaDestino, {
        dia: { fecha: m.fechaDestino, inicial: _pendFundirSegVacioRaw(), programado: _pendFundirSegVacioRaw() },
        ots: new Set(),
      });
    }
    const { dia, ots } = coladasPorFecha.get(m.fechaDestino);
    const seg = dia[m.campo];
    if (!ots.has(m.otId)) {
      seg.ots += 1;
      if (m.esBat) seg.batiplane.ots += 1;
      if (m.vencida) {
        seg.vencidas += 1;
        if (m.esBat) seg.batiplane.vencidas += 1;
      }
      if (m.sinPeso) {
        seg.ots_sin_peso += 1;
        if (m.esBat) seg.batiplane.ots_sin_peso += 1;
      }
      ots.add(m.otId);
    }
    seg.kg_pendientes += m.kg;
    if (m.esBat) seg.batiplane.kg_pendientes += m.kg;
  }
  for (const [fecha, { dia }] of coladasPorFecha) porFecha.set(fecha, dia);
  return porFecha;
}

// Fundido por fecha LITERAL (sin correr) -- el backend ya agrupa `dias` por
// fecha única, así que es un mapeo directo 1:1.
function _pendFundirFundidoPorFechaLiteral(dias) {
  const m = new Map();
  for (const d of (dias || [])) m.set(d.fecha, d.fundido);
  return m;
}

// 1 campaña (3 hornos, _pendFundirCampanaKg() kg) cuesta 2 días de taller
// (preparar + fundir), sin solapar -- usado por _pendFundirSimularSemanas y
// _pendFundirCapacidadSemanal para saber cuántas campañas entran por semana
// según los días de fundición configurados.
const _PEND_FUNDIR_DIAS_POR_CAMPANA = 2;
const _PEND_FUNDIR_DIAS_HABILES_SEMANA = 5;

// Kg que produce el horno hoy (y por lo tanto el tamaño de "campaña",
// _pendFundirCampanaKg = 3x esto) -- index.html es quien lo edita (input de
// "Kg que produce el horno hoy", ver _cargarHornoKg/guardarHornoKg) y avisa
// acá con _pendFundirSetHornoKg; kiosk.html solo lo lee (fetch propio a
// /api/horno/kg al arrancar). null hasta que alguno de los dos lo cargue =
// usar el default, igual criterio que index.html tenía antes en _hornoKg().
const _PEND_FUNDIR_HORNO_KG_DEFECTO = 1100;
let _pendFundirHornoKg = null;
function _pendFundirSetHornoKg(kg) { _pendFundirHornoKg = kg; }
function _pendFundirHornoKgValor() { const v = Number(_pendFundirHornoKg); return v > 0 ? v : _PEND_FUNDIR_HORNO_KG_DEFECTO; }
function _pendFundirCampanaKg() { return _pendFundirHornoKgValor() * 3; }

// Umbral para considerar una franja de _agruparPorMaterial "completa" en
// _pendFundirCargarSecuenciaColadas (pedido explícito del usuario: "los 3
// grupos tengan al menos 950kg cada uno", de una franja de ~1000kg) --
// proporcional a _pendFundirHornoKgValor(), no un número fijo, para que
// siga teniendo sentido si cambia "Kg que produce el horno hoy".
const _PEND_FUNDIR_UMBRAL_FRANJA = 0.95;

// Días por semana realmente dedicados a fundir (pedido explícito del
// usuario, "para poder elegir cómo organizar los kg") -- mismo patrón que
// el horno kg: valor único para toda la planta (GET/POST /api/fundicion/dias_semana),
// index.html lo edita (casilla debajo del calendario) y avisa acá con
// _pendFundirSetDiasFundicionSemana; kiosk.html solo lo lee. Determina
// cuántas fundiciones entran por semana en el plan semanal (_pendFundirSimularSemanas)
// antes de que el resto se corra a la semana siguiente y se marque esa
// semana como atrasada.
const _PEND_FUNDIR_DIAS_FUNDICION_DEFECTO = 5;
let _pendFundirDiasFundicionSemana = null;
function _pendFundirSetDiasFundicionSemana(dias) { _pendFundirDiasFundicionSemana = dias; }
function _pendFundirDiasFundicionSemanaValor() { const v = Number(_pendFundirDiasFundicionSemana); return v > 0 ? v : _PEND_FUNDIR_DIAS_FUNDICION_DEFECTO; }
// Fundiciones que entran por semana con esa cantidad de días -- 1 campaña
// cuesta _PEND_FUNDIR_DIAS_POR_CAMPANA (2) días de taller, sin solapar.
function _pendFundirCapacidadSemanal() {
  const dias = Math.min(_pendFundirDiasFundicionSemanaValor(), _PEND_FUNDIR_DIAS_HABILES_SEMANA);
  return Math.floor(dias / _PEND_FUNDIR_DIAS_POR_CAMPANA);
}

function _pendFundirMesesLabel(m) {
  if (m === 1) return 'Este mes';
  const now = new Date();
  const desde = new Date(now.getFullYear(), now.getMonth() - m + 1, 1);
  return _CAL_MESES[desde.getMonth()].slice(0, 3) + ' ' + desde.getFullYear() + ' — Hoy';
}

// Piezas que todavía faltan de esa fila de Vencidos/Próximos/Entregados:
// pedida - lo ya hecho. "Lo ya hecho" depende de la tabla -- en
// vencidos/próximos es lo neto producido (lo que ya no hace falta fundir),
// en entregados es lo entregado (lo que falta para completar el despacho).
// Separado de _pendFundirPendienteKgFila (que lo multiplica por el peso de
// la pieza) porque _partirEnDivisiones necesita las piezas ENTERAS, no el kg
// continuo -- una OT no se corta a la mitad de una pieza.
function _pendFundirPiezasPendientesFila(r, key) {
  const ped = r.cantidadpedida || 0;
  const hecho = key === 'entregados'
    ? (r.tot_entregada || 0)
    : Math.max(0, (r.tot_producida || 0) - (r.tot_rechazada || 0));
  return Math.max(0, ped - hecho);
}

// Kg que todavía faltan de esa fila: piezas pendientes * peso de la pieza.
// null si la pieza no tiene peso cargado (kg-miss).
function _pendFundirPendienteKgFila(r, key) {
  if (!r.peso_kg) return null;
  return _pendFundirPiezasPendientesFila(r, key) * r.peso_kg;
}

// Agrupa las OTs (en el orden que trae la API) en divisiones de
// _pendFundirCampanaKg() kg. Una OT que cae justo en el límite NO se
// duplica en dos filas -- se muestra una sola vez, con mitad de cada color
// en la fila, con lo que le falta a la campaña actual (kgCierra) y lo que
// abre la siguiente (kgAbre). La banda de una OT sin partir es la que ya
// estaba abierta ANTES de sumar su kg -- no la que cierra al sumarlo -- para
// que una OT que completa un múltiplo exacto de 3000 quede adentro de esa
// campaña en vez de arrancar sola la siguiente.
function _agruparEnCampanas(rows, key) {
  const tam = _pendFundirCampanaKg();
  let acum = 0;
  const filas = [];
  for (const r of rows) {
    const kgTotal = _pendFundirPendienteKgFila(r, key);
    const bandaInicio = Math.floor(acum / tam);
    if (kgTotal == null || kgTotal <= 0) {
      filas.push({ row: r, kg: kgTotal, banda: bandaInicio, banda2: null });
      continue;
    }
    const acumDespues = acum + kgTotal;
    const bandaFin = Math.floor((acumDespues - 0.005) / tam);
    if (bandaFin > bandaInicio) {
      const kgCierra = (bandaInicio + 1) * tam - acum;
      filas.push({ row: r, kg: kgTotal, banda: bandaInicio, banda2: bandaFin, kgCierra, kgAbre: kgTotal - kgCierra });
    } else {
      filas.push({ row: r, kg: kgTotal, banda: bandaInicio, banda2: null });
    }
    acum = acumDespues;
  }
  // Columna "Campaña" (rowspan, el TOTAL de la división) separada de la
  // columna "Kg" (por fila, sin merge). Una fila partida cierra el grupo en
  // curso con kgCierra (su rowspan la incluye) y kgAbre queda pendiente
  // para sumarse al total del próximo grupo apenas arranca.
  const grupos = [];
  let totalCampanas = 0;
  let pendienteAbre = 0;
  for (let i = 0; i < filas.length; i++) {
    const f = filas[i];
    totalCampanas = Math.max(totalCampanas, f.banda + 1, (f.banda2 != null ? f.banda2 : f.banda) + 1);
    const g = grupos.length ? grupos[grupos.length - 1] : null;
    const kgEstaFila = f.banda2 != null ? f.kgCierra : (f.kg || 0);
    if (g && g.banda === f.banda) {
      g.filas++;
      g.kg += kgEstaFila;
    } else {
      grupos.push({ banda: f.banda, filas: 1, kg: kgEstaFila + pendienteAbre, inicio: i });
      pendienteAbre = 0;
    }
    if (f.banda2 != null) pendienteAbre = f.kgAbre;
  }
  return { filas, grupos, totalCampanas };
}

// ── Agrupamiento "por materiales" (Vencidos/Próximos, y ahora la secuencia de
// coladas sugeridas del calendario) -- movido acá desde index.html para que
// kiosk.html también lo tenga: la secuencia de coladas sugeridas necesita el
// mismo agrupamiento por horno (nodulares en uno, grises en otro, ver
// _PEND_FUNDIR_GRUPOS) que ya usa esa vista, pedido explícito del usuario
// ("esa lógica ya existe"). _hornoKg()/_pendienteKg() de index.html pasan a
// ser _pendFundirHornoKgValor()/_pendFundirPendienteKgFila() acá.
function _dashGrupoMaterial(r) {
  const cod = r.codigo_material == null ? '' : String(r.codigo_material).trim();
  const gi = _PEND_FUNDIR_GRUPOS.findIndex(codigos => codigos.includes(cod));
  return gi >= 0 ? gi : _PEND_FUNDIR_GRUPOS.length;
}

// Color de la celda de cada division en la vista "por materiales". Cada grupo
// de materiales tiene un tono PRIMARIO propio (mismo orden que
// _PEND_FUNDIR_GRUPOS, y uno mas para "Otros materiales") y adentro de ese tono
// la variacion sale de CUALES de sus materiales estan presentes: el tono se
// corre segun la posicion promedio de los presentes dentro del grupo y la
// intensidad sube con la cantidad de materiales presentes (_tintaGrupoMaterial;
// es una capa de color sobre --surface2, asi la celda sigue siendo opaca, ver
// _campanaCellHtml en index.html). El grupo 2 · 1/2 es la excepcion: va en
// amarillos OSCUROS (y letras blancas), uno para el 2, otro para el 1/2 y uno
// intermedio si estan los dos (_estiloDivisionMaterial). Cada estilo trae
// también `linea`: el color solido con el que se dibuja la linea gruesa que
// CIERRA esa division.
const _GRUPO_AMARILLO = _PEND_FUNDIR_GRUPOS.findIndex(g => g.includes('2')); // el grupo 2 · 1/2
const _MATERIAL_GRUPO_HUE = [135, 45, 280, 215]; // verde (5·1·3·7), amarillo (2·1/2), violeta, gris azulado (otros)

function _tintaGrupoMaterial(gi, materiales) {
  const codigos = _PEND_FUNDIR_GRUPOS[gi] || [];
  const pos = materiales.map(m => codigos.indexOf(String(m))).filter(i => i >= 0);
  const base = _MATERIAL_GRUPO_HUE[Math.min(gi, _MATERIAL_GRUPO_HUE.length - 1)];
  const sat = gi >= _PEND_FUNDIR_GRUPOS.length ? 12 : 60;
  const media = pos.length ? pos.reduce((a, c) => a + c, 0) / pos.length : 0;
  const hue = Math.round(base + (media - (codigos.length - 1) / 2) * 16);
  const alpha = Math.min(0.5, 0.2 + 0.07 * Math.max(0, pos.length - 1));
  const c = 'hsla(' + hue + ',' + sat + '%,50%,' + alpha.toFixed(2) + ')';
  return { fondo: 'linear-gradient(' + c + ',' + c + '),var(--surface2)', linea: 'hsl(' + hue + ',' + sat + '%,45%)' };
}

// Fondo, color de texto (null = el de siempre) y color de la linea de cierre de
// la celda de una division. Amarillos con luminosidad 24%: dejan legible el
// texto blanco (contraste > 5:1 en los tres tonos).
function _estiloDivisionMaterial(gi, materiales) {
  const tiene2 = materiales.includes('2');
  const tiene12 = materiales.includes('1/2');
  // Amarillo = la division es del grupo 2 · 1/2. Un 1/2 que se acomodo en una
  // division de 5 · 1 · 3 · 7 (ver _MATERIAL_FLEXIBLE) no la vuelve amarilla.
  if (gi === _GRUPO_AMARILLO) {
    const hue = tiene2 && tiene12 ? 44 : tiene2 ? 50 : 38;
    return { fondo: 'hsl(' + hue + ',100%,24%)', texto: '#fff', linea: 'hsl(' + hue + ',100%,38%)' };
  }
  const t = _tintaGrupoMaterial(gi, materiales);
  return { fondo: t.fondo, texto: null, linea: t.linea };
}

// Material FLEXIBLE: el 1/2 se puede acomodar tanto con su grupo (2 · 1/2) como
// con 5 · 1 · 3 · 7. Sus filas no van a un grupo fijo: cada una se pone en el
// candidato (el primero de la lista es su grupo de siempre, y gana los empates)
// donde quede en la division MAS urgente -- asi una OT que vence manana no queda
// esperando en un grupo con poco kg, ni termina abajo de todo. El indice del
// candidato es la posicion del grupo en _PEND_FUNDIR_GRUPOS.
const _MATERIAL_FLEXIBLE = { '1/2': [1, 0] };

// Fecha de entrega mas urgente de la division donde caeria la fila `r` si se
// suma a `rs` (las filas del grupo, en orden de fecha), contando en el mismo
// orden y con el mismo criterio que _partirEnDivisiones: la division que le toca
// segun los kg acumulados de las filas con fecha anterior o igual, y de esa
// division la fila mas antigua que la toque (incluso una que se derrama desde la
// anterior). Si es la primera de su division, su propia fecha.
function _urgenciaSiEntra(rs, r, key) {
  const fechaR = r.fecha_entrega || '9999-12-31';
  const previas = [];
  let acum = 0;
  for (const x of rs) {
    const fx = x.fecha_entrega || '9999-12-31';
    if (fx > fechaR) break;
    const kg = _pendFundirPendienteKgFila(x, key) || 0;
    previas.push({ ini: acum, kg, fecha: fx });
    acum += kg;
  }
  const tam = _pendFundirHornoKgValor();
  const div = Math.floor(acum / tam);
  const desde = div * tam, hasta = (div + 1) * tam;
  for (const x of previas) {
    const toca = x.kg > 0 ? (x.ini < hasta && x.ini + x.kg > desde) : Math.floor(x.ini / tam) === div;
    if (toca) return x.fecha;
  }
  return fechaR;
}

// Reparte lo que falta de cada fila entre divisiones de `tam` kg, en el orden
// dado. Una fila que cruza un limite se parte en tantas partes como divisiones
// toque (a diferencia de _agruparEnCampanas, que la deja en una sola fila de
// dos colores): en esta vista las divisiones se reordenan y pueden terminar
// lejos una de otra, asi que cada parte tiene que poder ir a su division. Sin
// peso cargado (kg null) o ya cubierta (0): una sola parte, en la division donde
// cae, sin sumar kg.
//
// El corte entre dos partes cae siempre en un número ENTERO de piezas
// (pedido explícito del usuario: "dividirla por el múltiplo del peso de las
// piezas", nunca a mitad de una pieza) -- por eso ninguna división puede
// terminar pasándose de `tam` para "completarla": si no entra ni una pieza
// más en lo que queda de la división actual, esa división se cierra ahí
// (puede quedar un poco por debajo de `tam`) y la pieza arranca una
// división nueva y fresca. Única excepción, rarísima: una pieza más pesada
// que `tam` ella sola -- ahí no hay forma de no pasarse, se fuerza 1 pieza
// en esa división.
//
// Antes de cerrar una división con capacidad sin usar (pedido explícito del
// usuario: "optimizar el reparto para llegar a completar los 1000kg"), se
// busca entre las filas MENOS urgentes (las que todavía no tuvieron su
// turno) la que mejor aprovecha ese huequito sin pasarse (_mejorRelleno,
// maximiza el kg que entra entero). La fila que no entraba no pierde su
// lugar: su pieza arranca la división siguiente exactamente igual que si no
// hubiera relleno -- lo único que cambia es que ese hueco, antes
// desperdiciado, ahora lo cubre una fila que de otro modo iba a esperar más
// turnos. Por eso una fila puede terminar con tramos en MÁS de una división
// no consecutiva (parte donada temprano + su propio turno más tarde): los
// tramos se guardan en el orden en que se generan, que siempre es ascendente
// en división, así que "parte i/n" sigue significando lo mismo.
function _partirEnDivisiones(rows, key, tam) {
  const n = rows.length;
  const piezasDisp = new Array(n);
  const pesoPieza = new Array(n);
  const esVacia = new Array(n);
  const tramosPorFila = Array.from({ length: n }, () => []);
  for (let j = 0; j < n; j++) {
    const r = rows[j];
    const piezas = _pendFundirPiezasPendientesFila(r, key);
    const kgTotal = _pendFundirPendienteKgFila(r, key);
    if (kgTotal == null || kgTotal <= 0 || piezas <= 0) {
      esVacia[j] = true; piezasDisp[j] = 0; pesoPieza[j] = 0;
    } else {
      esVacia[j] = false; piezasDisp[j] = piezas; pesoPieza[j] = r.peso_kg;
    }
  }

  function mejorRelleno(desde, cabe) {
    let mejor = -1, mejorKg = 0;
    for (let k = desde; k < n; k++) {
      if (piezasDisp[k] <= 0 || pesoPieza[k] > cabe + 0.005) continue;
      const piezasAca = Math.min(piezasDisp[k], Math.floor((cabe + 0.005) / pesoPieza[k]));
      const kgAca = piezasAca * pesoPieza[k];
      if (kgAca > mejorKg) { mejor = k; mejorKg = kgAca; }
    }
    return mejor;
  }

  const partes = [];
  let acum = 0;
  for (let j = 0; j < n; j++) {
    if (esVacia[j]) {
      partes.push({ row: rows[j], kg: _pendFundirPendienteKgFila(rows[j], key), piezas: _pendFundirPiezasPendientesFila(rows[j], key), div: Math.floor(acum / tam), i: 1, n: 1 });
      continue;
    }
    if (piezasDisp[j] <= 0) {
      // Ya se cubrió entera como relleno del hueco de una fila anterior --
      // sus tramos ya quedaron guardados en el momento de donar.
      const tramos = tramosPorFila[j];
      tramos.forEach((t, k) => partes.push({ row: rows[j], kg: t.kg, piezas: t.piezas, div: t.div, i: k + 1, n: tramos.length }));
      continue;
    }
    let cursor = acum;
    while (piezasDisp[j] > 0) {
      const div = Math.floor(cursor / tam);
      const inicioDiv = div * tam;
      const cabe = (div + 1) * tam - cursor;
      let piezasAca = Math.floor((cabe + 0.005) / pesoPieza[j]);
      if (piezasAca <= 0) {
        if (cursor <= inicioDiv + 0.005) {
          // Pieza más pesada que una división entera -- no hay forma de
          // evitar pasarse, se fuerza 1 sola pieza acá.
          piezasAca = 1;
        } else {
          const donante = mejorRelleno(j + 1, cabe);
          if (donante < 0) {
            // Nadie de los que quedan entra en lo que sobra -- se cierra
            // (puede quedar por debajo de `tam`) y la siguiente arranca una
            // división nueva.
            cursor = (div + 1) * tam;
            continue;
          }
          const piezasDon = Math.min(piezasDisp[donante], Math.floor((cabe + 0.005) / pesoPieza[donante]));
          const kgDon = piezasDon * pesoPieza[donante];
          tramosPorFila[donante].push({ div, kg: kgDon, piezas: piezasDon });
          piezasDisp[donante] -= piezasDon;
          cursor += kgDon;
          continue;
        }
      }
      piezasAca = Math.min(piezasAca, piezasDisp[j]);
      const kgAca = piezasAca * pesoPieza[j];
      tramosPorFila[j].push({ div: Math.floor(cursor / tam), kg: kgAca, piezas: piezasAca });
      cursor += kgAca;
      piezasDisp[j] -= piezasAca;
    }
    // `cursor`, no `acum + kgTotal`: si esta fila (o un relleno donado en su
    // hueco) cerró alguna división antes de tiempo, esa capacidad quedó sin
    // usar -- `cursor` ya la salteó, pero `acum + kgTotal` la ignoraría y la
    // fila siguiente creería que ahí sigue habiendo lugar, apilando de más
    // en una división que en los hechos ya se cerró.
    acum = cursor;
    const tramos = tramosPorFila[j];
    tramos.forEach((t, k) => partes.push({ row: rows[j], kg: t.kg, piezas: t.piezas, div: t.div, i: k + 1, n: tramos.length }));
  }
  return partes;
}

function _agruparPorMaterial(rows, key) {
  const nGrupos = _PEND_FUNDIR_GRUPOS.length;
  const porGrupo = Array.from({ length: nGrupos + 1 }, () => []);
  const flexibles = [];
  for (const r of rows) {
    if (_MATERIAL_FLEXIBLE[String(r.codigo_material == null ? '' : r.codigo_material).trim()]) flexibles.push(r);
    else porGrupo[_dashGrupoMaterial(r)].push(r);
  }
  // Los flexibles, de la fecha mas cercana a la mas lejana: cada uno elige grupo
  // viendo lo que ya se acomodo antes (la lista del grupo se mantiene por fecha).
  flexibles.sort((a, b) => ((a.fecha_entrega || '9999') < (b.fecha_entrega || '9999') ? -1 : (a.fecha_entrega || '9999') > (b.fecha_entrega || '9999') ? 1 : 0));
  for (const r of flexibles) {
    const cands = _MATERIAL_FLEXIBLE[String(r.codigo_material).trim()];
    let mejor = null;
    for (const gi of cands) {
      const urg = _urgenciaSiEntra(porGrupo[gi], r, key);
      if (mejor === null || urg < mejor.urg) mejor = { gi, urg };
    }
    const lista = porGrupo[mejor.gi];
    const fr = r.fecha_entrega || '9999-12-31';
    let pos = lista.length;
    while (pos > 0 && (lista[pos - 1].fecha_entrega || '9999-12-31') > fr) pos--;
    lista.splice(pos, 0, r);
  }

  // 1) divisiones de cada grupo, con su fecha de entrega mas urgente
  const divisiones = [];
  porGrupo.forEach((rs, gi) => {
    if (!rs.length) return;
    const porDiv = new Map();
    for (const p of _partirEnDivisiones(rs, key, _pendFundirHornoKgValor())) {
      if (!porDiv.has(p.div)) porDiv.set(p.div, []);
      porDiv.get(p.div).push(p);
    }
    for (const [div, partes] of porDiv) {
      const fechas = partes.map(p => p.row.fecha_entrega).filter(Boolean).sort();
      divisiones.push({
        gi, div, partes,
        urg: fechas.length ? fechas[0] : '9999-12-31',
        kg: partes.reduce((s, p) => s + (p.kg || 0), 0),
      });
    }
  });
  // 2) orden global por esa fecha (empate: orden de los grupos, y dentro de un
  // grupo, el orden de sus divisiones)
  divisiones.sort((a, b) => (a.urg < b.urg ? -1 : a.urg > b.urg ? 1 : (a.gi - b.gi) || (a.div - b.div)));

  // 3) Una fila que cruza el limite de una division va SIEMPRE partida: una fila
  // por parte, cada una en su division con su kg y la etiqueta "parte i/n" (no se
  // junta en una sola fila de dos colores como en campañas -- aca las divisiones
  // se reordenan y pueden quedar lejos una de otra).
  const filas = [], grupos = [];
  divisiones.forEach((d, k) => {
    const inicio = filas.length;
    for (const p of d.partes) {
      filas.push({ row: p.row, kg: p.kg, piezas: p.piezas, banda: k, banda2: null, parte: p.n > 1 ? p.i + '/' + p.n : null });
    }
    // Materiales que tiene la division (los de la columna Material de sus
    // filas), en orden numerico: se ve en la propia celda de la division, ver
    // _campanaCellHtml en index.html.
    const materiales = [...new Set(d.partes.map(p => p.row.codigo_material).filter(c => c != null && c !== '').map(String))]
      .sort((a, b) => (parseFloat(a) || 0) - (parseFloat(b) || 0) || (a < b ? -1 : a > b ? 1 : 0));
    const estilo = _estiloDivisionMaterial(d.gi, materiales);
    // gi/urg (grupo de material e fecha mas urgente de ESTA division, antes
    // de que el orden global los mezcle) -- los necesita _pendFundirCargarSecuenciaColadas
    // para repartir por horno en vez de por posicion en la lista plana.
    grupos.push({ banda: k, filas: filas.length - inicio, kg: d.kg, inicio, materiales, fondo: estilo.fondo, colorTexto: estilo.texto, linea: estilo.linea, gi: d.gi, urg: d.urg });
  });
  return { filas, grupos, totalCampanas: divisiones.length };
}

// Fundiciones de la fila, con la misma precisión para ambos modos.
function _pendFundirFmtNecesarias(n) {
  return Number(n).toLocaleString('es-AR', { minimumFractionDigits: 0, maximumFractionDigits: 1 });
}

function _pendFundirRangoFundicionesSemana(fecha) {
  const desde = _pendFundirClaveSemanaISO(_fechaISO(fecha));
  const [año, mes, dia] = desde.split('-').map(Number);
  return { desde, hasta: _fechaISO(new Date(año, mes - 1, dia + 6)) };
}

function _pendFundirBotonFundiciones(necesarias, rango, alcance, texto = _pendFundirFmtNecesarias(necesarias)) {
  const datos = {
    ...rango, alcance, necesarias, modo: _pendFundirCalModo,
    meses: _pendFundirCalData.meses, kgPorCampana: _pendFundirCampanaKg(),
  };
  const etiqueta = `Ver OT del cálculo · ${alcance} · ${_pendFundirFmtNecesarias(necesarias)} fundiciones`;
  return `<button type="button" class="cal-fundiciones-num" data-fundiciones="${_pendFundirEsc(JSON.stringify(datos))}"
    aria-label="${_pendFundirEsc(etiqueta)}" title="${_pendFundirEsc(etiqueta)}"
    onclick="_pendFundirAbrirFundiciones(event, this)">${texto}</button>`;
}

function _pendFundirCeldaSemanalHtml(info, rango) {
  info = info || { necesarias: 0 };
  const verVencimiento = _pendFundirCalModo === 'vencimiento';
  const alerta = info.atrasado ? _pendFundirBotonAlerta(info, '&#9888;', 'cal-aviso-atraso', 'Ver motivo del atraso previsto') : '';
  const title = verVencimiento
    ? `Grupos de ${fmtKg(_pendFundirCampanaKg())} que vencen esta semana`
    : 'Fundiciones necesarias esta semana para que nada cruce su fecha de entrega sin fundirse';
  return `<div class="cal-celda cal-sem-nec${info.atrasado ? ' cal-sem-nec-atrasada' : ''}" title="${title} · Del ${fmtFechaCorta(rango.desde)} al ${fmtFechaCorta(rango.hasta)}">${_pendFundirBotonFundiciones(info.necesarias, rango, 'Fundiciones de la semana')}${alerta}</div>`;
}

function _pendFundirPlanDelMes(diasVisibles, porFecha, planSemanal) {
  const fin = _fechaISO(diasVisibles.at(-1));
  const finAlertas = _pendFundirHorizonteAlertas();
  const plan = planSemanal
    ? new Map([...planSemanal].map(([semana, info]) => [semana, { ...info }]))
    : _pendFundirPlanSemanalHasta(fin > finAlertas ? fin : finAlertas);
  if (_pendFundirCalModo === 'vencimiento') {
    const kgPorSemana = new Map();
    for (const [fecha, dia] of porFecha) {
      const semana = _pendFundirClaveSemanaISO(fecha);
      const kg = dia.inicial.kg_pendientes + dia.programado.kg_pendientes;
      kgPorSemana.set(semana, (kgPorSemana.get(semana) || 0) + kg);
    }
    for (const [semana, info] of plan) info.necesarias = (kgPorSemana.get(semana) || 0) / _pendFundirCampanaKg();
    for (const [semana, kg] of kgPorSemana) {
      if (kg > 0 && !plan.has(semana)) plan.set(semana, { necesarias: kg / _pendFundirCampanaKg(), atrasado: false });
    }
  }
  return plan;
}

function _pendFundirBotonAlerta(datos, texto, clase, etiqueta) {
  return `<button type="button" class="${clase}" aria-label="${etiqueta}" title="${etiqueta}" data-alerta="${_pendFundirEsc(JSON.stringify(datos))}" onclick="_pendFundirAbrirAlerta(event, this)">${texto}</button>`;
}

async function _pendFundirAbrirAlerta(event, boton) {
  event.stopPropagation();
  const datos = JSON.parse(boton.dataset.alerta);
  let dlg = $id('pend-fundir-alerta-dialog');
  if (!dlg) {
    dlg = document.createElement('dialog');
    dlg.id = 'pend-fundir-alerta-dialog';
    dlg.setAttribute('aria-labelledby', 'pend-fundir-alerta-titulo');
    dlg.addEventListener('click', e => { if (e.target === dlg) dlg.close(); });
    document.body.append(dlg);
  }
  const titulo = datos.atrasado ? 'Riesgo de atraso' : 'OT vencidas';
  let detalle;
  if (datos.atrasado) {
    detalle = `<p>Para la semana del ${fmtFechaCorta(datos.desde)} al ${fmtFechaCorta(datos.hasta)}, la carga acumulada supera la capacidad configurada.</p>
      <dl><dt>Carga por fundir hasta esa semana</dt><dd>${fmtKg(datos.demandaAcumulada)}</dd>
      <dt>Capacidad acumulada hasta esa semana</dt><dd>${fmtKg(datos.capacidadAcumulada)}</dd>
      <dt>Faltan cubrir</dt><dd>${fmtKg(datos.deficitKg)}</dd>
      <dt>Días de fundición configurados por semana</dt><dd>${fmt(datos.diasConfigurados)}</dd>
      <dt>Feriados y puentes en esa semana</dt><dd>${fmt(datos.noLaborables)}</dd>
      <dt>Días hábiles en esa semana</dt><dd>${fmt(datos.diasHabiles)}</dd>
      <dt>Capacidad en esa semana</dt><dd>${fmtKg(datos.capacidad * datos.kgPorCampana)}</dd>
      <dt>Capacidad por campaña</dt><dd>${fmtKg(datos.kgPorCampana)}</dd></dl>
      <p>Período seleccionado de ${fmt(datos.meses)} ${datos.meses === 1 ? 'mes' : 'meses'}.</p>`;
  } else {
    const fecha = !datos.inicioCasilla ? '' : datos.inicioCasilla === datos.finCasilla
      ? ' en la casilla del ' + fmtFechaCorta(datos.inicioCasilla)
      : ' del ' + fmtFechaCorta(datos.inicioCasilla) + ' al ' + fmtFechaCorta(datos.finCasilla);
    const alcance = datos.alcance ? ' (' + _pendFundirEsc(datos.alcance) + ')' : '';
    const fechas = datos.desde ? `<dt>Fechas previstas</dt><dd>${fmtFechaCorta(datos.desde)}${datos.hasta !== datos.desde ? ' al ' + fmtFechaCorta(datos.hasta) : ''}</dd>` : '';
    detalle = `<p>Hay ${fmt(datos.vencidas)} OT${alcance}${fecha} con fecha prevista anterior a hoy (${fmtFechaCorta(datos.hoy)}) que todavía están pendientes de fundir.</p>
      ${datos.kg != null ? `<dl>${fechas}<dt>Kilos pendientes con peso cargado</dt><dd>${fmtKg(datos.kg)}</dd></dl>` : ''}`;
  }
  dlg.innerHTML = `<div class="pend-fundir-alerta-contenido">
    <div class="pend-fundir-alerta-encabezado">
      <h3 id="pend-fundir-alerta-titulo">${titulo}</h3>
      <button type="button" class="page-btn pend-fundir-imprimir" disabled>&#128438; Imprimir</button>
    </div>
    ${detalle}
    <h4>${datos.atrasado ? 'OT incluidas en la carga acumulada' : 'OT vencidas incluidas'}</h4>
    <div class="pend-fundir-alerta-lista" aria-live="polite">Cargando OT…</div>
    <form method="dialog"><button class="page-btn" autofocus>Cerrar</button></form></div>`;
  const lista = dlg.querySelector('.pend-fundir-alerta-lista');
  const imprimir = dlg.querySelector('.pend-fundir-imprimir');
  if (!dlg.open) dlg.showModal();
  try {
    const filas = await _pendFundirFilasAlerta(datos);
    if (!lista.isConnected) return;
    lista.innerHTML = _pendFundirTablaDetalleHtml(filas, { esAlerta: true });
    imprimir.disabled = !filas.length;
    imprimir.addEventListener('click', () => _imprimirPendFundirFilas(titulo, filas, { esAlerta: true, detalle }));
  } catch (e) {
    lista.textContent = 'No se pudo cargar la lista de OT.';
  }
}

function _pendFundirAlertaVencida(vencidas, fechas, alcance, filtros = {}) {
  if (!vencidas) return '';
  const [inicioCasilla, finCasilla = inicioCasilla] = Array.isArray(fechas) ? fechas : [fechas];
  return _pendFundirBotonAlerta(
    { vencidas, inicioCasilla, finCasilla, alcance, hoy: _fechaISO(new Date()),
      meses: _pendFundirCalData.meses, modo: _pendFundirCalModo, ...filtros },
    '', 'cal-aviso-vencido', 'Ver por qué hay OT vencidas'
  );
}

async function _pendFundirFilasAlerta(datos) {
  const { inicioCasilla, finCasilla, modo } = datos;
  const esSugerido = inicioCasilla && modo === 'sugerido';
  const esDia = inicioCasilla && inicioCasilla === finCasilla;
  const enCasilla = fecha => fecha >= inicioCasilla && fecha <= finCasilla;
  const fechaPrevista = r => (r.fechaprevista || '').slice(0, 10);
  const campo = r => _pendFundirCampoDeEstado((r.estado || '').toUpperCase());
  const filtrarEtiqueta = filas => filas.filter(r => {
    const esBatiplane = String(r.codigo_cliente || '').toUpperCase() === 'BA3';
    return (!datos.campo || campo(r) === datos.campo)
      && (datos.batiplane == null || datos.batiplane === esBatiplane);
  });
  const ciclos = esSugerido ? (_pendFundirSecuenciaColadas || []).filter(c => enCasilla(c.fechaColada)) : [];
  const programadas = ciclos.flatMap(ciclo => _pendFundirFilasColada(ciclo)
    .filter(r => fechaPrevista(r) && fechaPrevista(r) < datos.hoy)
    .map(r => ({ ...r, fecha_colada_sugerida: ciclo.fechaColada })));
  if (esDia && ciclos.length) return filtrarEtiqueta(programadas);

  const params = { meses: datos.meses, por_calendario: true };
  if (esDia && !esSugerido) params.fecha = inicioCasilla;
  const filas = await api('/api/dashboard/pendiente_fundir/detalle?' + _pendFundirQS(params));
  const pendientes = filas.filter(r => campo(r) && fechaPrevista(r));
  if (datos.atrasado) {
    return pendientes.filter(r => _pendFundirProximoHabil(fechaPrevista(r)) <= datos.hasta);
  }
  const vencidas = pendientes.filter(r => fechaPrevista(r) < datos.hoy);
  if (!inicioCasilla) return vencidas;
  if (!esSugerido) return filtrarEtiqueta(vencidas.filter(r => enCasilla(fechaPrevista(r))));
  const idsMovidas = _pendFundirOtIdsClaimedPorSecuencia();
  const fechasColadas = new Set(ciclos.map(c => c.fechaColada));
  const sinColada = vencidas.filter(r => {
    const fecha = _pendFundirProximoHabil(fechaPrevista(r));
    return enCasilla(fecha) && !idsMovidas.has(r.ot_id) && !fechasColadas.has(fecha);
  });
  return filtrarEtiqueta(programadas.concat(sinColada));
}

function _pendFundirAlertasHtml(dias, plan, meses) {
  if (!dias) return '';
  const hoy = _fechaISO(new Date());
  const horizonte = _pendFundirHorizonteAlertas();
  const vencidas = { hoy, meses, vencidas: 0, kg: 0, desde: '', hasta: '' };
  for (const d of dias) {
    const ots = d.inicial.ots + d.programado.ots;
    if (d.fecha >= hoy || !ots) continue;
    vencidas.vencidas += ots;
    vencidas.kg += d.inicial.kg_pendientes + d.programado.kg_pendientes;
    if (!vencidas.desde || d.fecha < vencidas.desde) vencidas.desde = d.fecha;
    if (d.fecha > vencidas.hasta) vencidas.hasta = d.fecha;
  }
  const atraso = [...plan.values()].find(info => info.atrasado && info.desde <= horizonte);
  return (vencidas.vencidas ? _pendFundirBotonAlerta(vencidas,
    '&#9888; ' + fmt(vencidas.vencidas) + ' OT vencidas', 'cal-alerta-banner', 'Ver motivo de las OT vencidas') : '')
    + (atraso ? _pendFundirBotonAlerta(atraso,
      '&#9888; Riesgo de atraso en los próximos 60 días', 'cal-alerta-banner', 'Ver motivo del atraso previsto') : '');
}

// Casilla modificable "Días de fundición por semana" (pedido explícito del
// usuario) -- valor único para toda la planta (GET/POST /api/fundicion/dias_semana,
// mismo patrón que "Kg que produce el horno hoy"). index.html la deja
// editable (pone _pendFundirPuedeEditarDiasFundicion = true tras loguearse);
// kiosk.html (pantalla pública sin login, el POST exige auth) la muestra
// solo de lectura.
let _pendFundirPuedeEditarDiasFundicion = false;
function _pendFundirCalConfigHtml() {
  const id = 'pend-fundir-dias-fundicion';
  const valor = _pendFundirDiasFundicionSemanaValor();
  const cap = _pendFundirCapacidadSemanal();
  const soloLectura = !_pendFundirPuedeEditarDiasFundicion;
  return `<div style="display:flex;align-items:center;gap:8px;margin-top:10px;padding:8px 12px;border:1px solid var(--border);border-radius:8px;background:var(--surface2);font-size:12px;flex-wrap:wrap">
    <span>D&iacute;as de fundici&oacute;n por semana:</span>
    <input id="${id}" type="number" min="0.5" max="7" step="0.5" value="${valor}"${soloLectura ? ' disabled' : ''}
      style="width:60px;padding:4px 6px;border-radius:5px;border:1px solid var(--border);background:var(--bg);color:var(--fg);font-size:12px">
    ${soloLectura ? '' : `<button class="page-btn" style="font-size:11px;padding:3px 9px" onclick="_pendFundirGuardarDiasFundicion('${id}')">Guardar</button>`}
    <span style="color:var(--muted)">&rarr; ${cap} fundici&oacute;n${cap === 1 ? '' : 'es'}/semana de capacidad (${_PEND_FUNDIR_DIAS_POR_CAMPANA} d&iacute;as cada una)</span>
  </div>`;
}

async function _pendFundirGuardarDiasFundicion(inputId) {
  const inp = $id(inputId);
  const dias = Number(String(inp?.value || '').replace(',', '.'));
  if (!(dias > 0) || !isFinite(dias) || dias > 7) { alert('Ingresá un número de días entre 0 y 7.'); return; }
  try {
    const d = await api('/api/fundicion/dias_semana', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ dias }) });
    _pendFundirSetDiasFundicionSemana(d.dias);
  } catch (e) { alert('No se pudo guardar: ' + e.message); return; }
  if (_pendFundirIds) _renderPendFundirCalendario(_pendFundirIds.canvasId);
  if (typeof _renderAlertaAtrasadosDashboard === 'function') _renderAlertaAtrasadosDashboard();
}

function _renderPendFundirCalendarioMensual(el) {
  const cursor = _pendFundirCalCursor;
  const año = cursor.getFullYear(), mes = cursor.getMonth();
  // Modo "sugerido": lo que la secuencia de coladas sugeridas ya se llevó a
  // un día de colada puntual se mueve de su día de origen al de destino --
  // pedido explícito del usuario ("que se muevan las OT en el calendario...
  // al día que las tomó"). _renderPendFundirCalendario ya esperó a que
  // _pendFundirSecuenciaColadas esté resuelta antes de llamar acá.
  // Modo "vencimiento": no se mueve nada -- cada OT se cuenta en su propia
  // fecha de entrega (ver _pendFundirCalModo).
  const verVencimiento = _pendFundirCalModo === 'vencimiento';
  const porFecha = _pendFundirAgruparPorFechaEfectiva(_pendFundirCalData.dias, verVencimiento);
  if (!verVencimiento) _pendFundirMoverPorFechaEfectiva(porFecha, _pendFundirSecuenciaColadas);
  // En vencimiento se muestran las fundidas en su fecha prevista.
  const fundidoPorFecha = verVencimiento ? _pendFundirFundidoPorFechaLiteral(_pendFundirCalData.dias) : null;

  const diasVisibles = _pendFundirDiasDelMes(año, mes);
  const hoyStr = _fechaISO(new Date());
  const planSemanal = _pendFundirPlanDelMes(diasVisibles, porFecha);

  // Coladas reales (Ajuste de Composición) del mes que se está mostrando --
  // cacheadas por mes para no repetir el pedido en cada clic de "anterior/
  // siguiente" si ya se había cargado antes dentro de esta misma visita.
  // _renderPendFundirCalendario (punto de entrada común) ya esperó a que
  // esté resuelta antes de llamar acá -- no hace falta dispararla de nuevo.
  const claveMes = _fechaISO(diasVisibles[0]) + '/' + _fechaISO(diasVisibles.at(-1));
  const coladasReales = _pendFundirColadasRealesCache[claveMes] || {};
  // Secuencia de coladas sugeridas (ver _pendFundirCargarSecuenciaColadas) --
  // Map por fecha para O(1) en el loop de abajo. Un mismo día nunca es
  // preparación de un ciclo Y colada de otro a la vez (preparar+fundir no se
  // solapan), así que no hace falta resolver esa colisión. Vacía en modo
  // "vencimiento": sin ella, prepPorFecha/coladaPorFecha quedan vacíos más
  // abajo y cada celda cae sola en el camino literal (_pendFundirCalAbrirDia,
  // sin tags Preparación/Sugerido) -- no hace falta otro if.
  const secuenciaColadas = verVencimiento ? [] : (_pendFundirSecuenciaColadas || []);
  const prepPorFecha = new Set(secuenciaColadas.map(c => c.fechaPrep).filter(Boolean));
  const coladaPorFecha = new Map(secuenciaColadas.map(c => [c.fechaColada, c]));

  const celdasArr = [];
  for (const fecha of diasVisibles) {
    const fechaStr = _fechaISO(fecha);
    const fueraMes = fecha.getMonth() !== mes;
    const dia = fecha.getDate();
    const etiquetaDia = fueraMes ? dia + ' ' + _CAL_MESES[fecha.getMonth()].slice(0, 3).toLowerCase() : dia;
    const d = porFecha.get(fechaStr);
    const fundido = fundidoPorFecha?.get(fechaStr);
    const entregado = verVencimiento ? _pendFundirCalData.entregadas?.[fechaStr] : null;
    const esHoy = fechaStr === hoyStr;
    const vencidas = (d?.inicial.vencidas || 0) + (d?.programado.vencidas || 0);
    const tieneDatos = (d && (d.inicial.ots || d.programado.ots)) || (fundido && fundido.ots) || entregado?.ots;
    // Un día "Sugerido: colada" abre las OT que esa secuencia le asignó
    // (_pendFundirCalAbrirDiaSugerido), no las que vencen literalmente ese
    // día -- pedido explícito del usuario ("mover las OT en el calendario
    // para ver todo lo sugerido a fundir").
    const esDiaSugerido = coladaPorFecha.has(fechaStr);
    const clickAttr = esDiaSugerido
      ? ` style="cursor:pointer" onclick="_pendFundirCalAbrirDiaSugerido('${fechaStr}')"`
      : tieneDatos ? ` style="cursor:pointer" onclick="_pendFundirCalAbrirDia('${fechaStr}')"` : '';
    const info = _pendFundirFeriadosCache[fecha.getFullYear()]?.[fechaStr];
    const tipoDia = info ? info.tipo : null;
    const claseCelda = tipoDia === 'puente' ? ' cal-puente-dia' : (tipoDia === 'feriado' || tipoDia === 'finde') ? ' cal-nolaborable' : '';
    // El nombre va escrito en la celda (hay lugar) en vez de solo en un
    // tooltip -- fin de semana no lleva nombre, "Sáb"/"Dom" ya lo dice la
    // columna.
    const nombreDiaHtml = info && info.nombre && tipoDia !== 'finde'
      ? `<div class="cal-feriado-nombre">${_pendFundirEsc(info.nombre)}</div>` : '';
    // Coladas reales de Ajuste de Composición ese día (distinto de "Fundido",
    // que sale del estado de la OT en Access) -- puede haber varias.
    const coladasDia = coladasReales[fechaStr];
    const coladaRealHtml = coladasDia
      ? `<div class="cal-badge cal-colada-real" title="${coladasDia.map(c => _pendFundirEsc(c.colada)).join(', ')}">&#9879; ${coladasDia.length} colada${coladasDia.length === 1 ? '' : 's'} real${coladasDia.length === 1 ? '' : 'es'}</div>`
      : '';
    // Secuencia de coladas sugeridas (según la última real) -- un día es
    // preparación, el siguiente es el sugerido para fundir con sus
    // materiales/kg (3 divisiones de _agruparPorMaterial, ~3000kg).
    const esPrep = prepPorFecha.has(fechaStr);
    const cicloColada = coladaPorFecha.get(fechaStr);
    const esSugerido = !!cicloColada;
    const marcaSugerida = vencidas ? ' cal-tag-vencido' : '';
    const sinPesoSugerida = (d?.inicial.ots_sin_peso || 0) + (d?.programado.ots_sin_peso || 0);
    const sugerenciaHtml = esPrep
      ? '<div class="cal-sugerencia cal-sugerencia-prep">Preparaci&oacute;n</div>'
      : esSugerido
      ? `<div class="cal-sugerencia cal-sugerencia-colada${marcaSugerida}${sinPesoSugerida ? ' cal-tag-sin-peso' : ''}" title="${cicloColada.divisiones.map(dv => (dv.materiales || []).join('/') + ': ' + fmtKg(dv.kg)).join(' &middot; ')}${marcaSugerida ? ' · Incluye OT vencidas' : ''}${sinPesoSugerida ? ' · ' + fmt(sinPesoSugerida) + ' OT sin peso cargado' : ''}"><button type="button" class="cal-sugerencia-enlace" onclick="event.stopPropagation();_pendFundirCalAbrirDiaSugerido('${fechaStr}')">Sugerido: colada (${fmtKg(cicloColada.divisiones.reduce((s, dv) => s + (dv.kg || 0), 0))})</button>${_pendFundirAlertaVencida(vencidas, fechaStr, 'Colada sugerida')}</div>`
      : '';
    const html = `<div class="cal-celda${fueraMes ? ' cal-fuera-mes' : ''}${esHoy ? ' cal-hoy' : ''}${vencidas ? ' cal-vencida' : ''}${claseCelda}${esPrep ? ' cal-dia-prep' : ''}${esSugerido ? ' cal-dia-sugerido' : ''}" data-fecha="${fechaStr}"${clickAttr}>
      <div class="cal-num${_pendFundirClaseDia(tipoDia)}">${etiquetaDia}</div>
      ${nombreDiaHtml}
      ${d ? _pendFundirCalBadgeHtml(_pendFundirCalNormSeg(d.inicial), 'cal-ini', 'Inicial', 'OT', fechaStr) : ''}
      ${d ? _pendFundirCalBadgeHtml(_pendFundirCalNormSeg(d.programado), 'cal-prog', 'Programado', 'OT', fechaStr) : ''}
      ${fundido ? _pendFundirCalBadgeHtml(_pendFundirCalNormSeg(fundido), 'cal-fund', 'Fundido') : ''}
      ${entregado ? _pendFundirCalBadgeHtml(_pendFundirCalNormSeg(entregado), 'cal-ent', 'Entregadas', 'entregadas') : ''}
      ${coladaRealHtml}
      ${sugerenciaHtml}
    </div>`;
    celdasArr.push(html);
  }
  let celdas = '';
  let totalSemanas = 0;
  for (let i = 0; i < celdasArr.length; i += 7) {
    celdas += celdasArr.slice(i, i + 7).join('');
    const rango = _pendFundirRangoFundicionesSemana(diasVisibles[i + 3]);
    const info = planSemanal.get(rango.desde);
    totalSemanas += info?.necesarias || 0;
    celdas += _pendFundirCeldaSemanalHtml(info, rango);
  }
  const rangoTotal = {
    desde: _pendFundirRangoFundicionesSemana(diasVisibles[3]).desde,
    hasta: _pendFundirRangoFundicionesSemana(diasVisibles.at(-4)).hasta,
  };

  el.innerHTML = `
    <div style="display:flex;align-items:center;justify-content:center;gap:14px;margin-bottom:10px">
      <button class="page-btn" style="padding:3px 10px" onclick="_pendFundirCalCambiarPeriodo(-1)">&#8249;</button>
      <span style="font-size:13px;font-weight:600;min-width:150px;text-align:center">${_CAL_MESES[mes]} ${año}</span>
      <button class="page-btn" style="padding:3px 10px" onclick="_pendFundirCalCambiarPeriodo(1)">&#8250;</button>
      ${_pendFundirCalVistaBtnsHtml()}
      ${_pendFundirCalModoBtnsHtml()}
      ${_pendFundirCalImprimirBtnHtml()}
    </div>
    ${_pendFundirAlertasHtml(_pendFundirCalData.dias, planSemanal, _pendFundirCalData.meses)}
    <div class="cal-grid cal-header cal-grid-sem">${_pendFundirDiasSemanaOrdenadas().map(d => `<div class="cal-dow">${d}</div>`).join('')}<div class="cal-dow cal-dow-sem" title="${verVencimiento ? 'Grupos de ' + fmtKg(_pendFundirCampanaKg()) + ' que vencen esa semana' : 'Fundiciones necesarias esa semana'}">Fundiciones<br>por semana</div></div>
    <div class="cal-grid cal-grid-sem">${celdas}</div>
    <div class="cal-grid cal-grid-sem cal-total-semanas">
      <span>Total de las semanas visibles</span><strong>${_pendFundirBotonFundiciones(totalSemanas, rangoTotal, 'Total de las semanas visibles')}</strong>
    </div>
    <div style="display:flex;gap:14px;font-size:10px;color:var(--muted);margin-top:6px;flex-wrap:wrap">
      <span><span style="color:var(--red);font-weight:700">N&uacute;mero</span> en rojo: fin de semana o feriado</span>
      <span><span style="color:var(--yellow);font-weight:700">N&uacute;mero</span> en amarillo: puente (no laborable)</span>
      <span>&#128293; ${verVencimiento ? `grupos de ${fmtKg(_pendFundirCampanaKg())} que vencen esa semana` : 'fundiciones necesarias esa semana, para no atrasarte'}</span>
      <span class="pend-fundir-aviso-sin-peso">Borde amarillo: OT sin peso cargado</span>
      <span>&#9879; colada(s) real(es) ese d&iacute;a, seg&uacute;n Ajuste de Composici&oacute;n</span>
      <span><span style="color:#7cb342;font-weight:700">Preparaci&oacute;n</span>/<span style="color:#ffa726;font-weight:700">Sugerido: colada</span>: pr&oacute;ximos pasos seg&uacute;n la &uacute;ltima colada real</span>
    </div>
    ${_pendFundirCalConfigHtml()}
    ${_pendFundirCalSinFechaHtml()}`;
}

// Cuenta feriados + puentes (NO fines de semana -- esos ya están afuera de
// la cuenta de "días de fundición por semana" por diseño, un número que de
// por sí asume Lun-Vie) en un rango de fechas [desde, hasta] inclusive,
// usando el cache de feriados ya cargado -- para descontarlos de la
// capacidad de ESA semana puntual en _pendFundirSimularSemanas (pedido
// explícito del usuario: la columna de "cuántas fundir esa semana" no
// reflejaba un puente/feriado de esa semana en particular, solo usaba el
// valor configurado a secas).
function _pendFundirNoLaborablesEntreSemana(desdeStr, hastaStr) {
  if (!desdeStr || !hastaStr) return 0;
  let n = 0;
  const [y1, m1, d1] = desdeStr.split('-').map(Number);
  const [y2, m2, d2] = hastaStr.split('-').map(Number);
  let cursor = new Date(y1, m1 - 1, d1);
  const fin = new Date(y2, m2 - 1, d2);
  while (cursor <= fin) {
    const fechaStr = _fechaISO(cursor);
    const info = _pendFundirFeriadosCache[cursor.getFullYear()] && _pendFundirFeriadosCache[cursor.getFullYear()][fechaStr];
    const dia = cursor.getDay();
    if (dia >= 1 && dia <= 5 && (info?.tipo === 'feriado' || info?.tipo === 'puente')) n++;
    cursor = new Date(cursor.getFullYear(), cursor.getMonth(), cursor.getDate() + 1);
  }
  return n;
}

// Simula semana a semana (bloques en orden cronológico, cada uno con al
// menos `.kgFresco`, y opcionalmente `.desde`/`.hasta` -- ver
// _pendFundirNoLaborablesEntreSemana) cuántas fundiciones hacen falta y si
// esa semana queda atrasada. Dos pasadas independientes, con la capacidad
// configurable _pendFundirCapacidadSemanal ("Días de fundición por
// semana"), reducida POR BLOQUE según los feriados/puentes que caigan
// dentro de ese rango puntual (sin `.desde`/`.hasta`, usa la capacidad
// configurada a secas -- hoy ningún caller la omite, pero no hay por qué
// exigirla):
//
// 1) Atrasado = pregunta ESTRUCTURAL, no depende de cómo se ordene el
//    trabajo: si ni fundiendo a pleno desde la primera semana se llega a
//    cubrir lo que va venciendo acumulado hasta ahí, esa semana (y lo que
//    dependa de ese arrastre) queda atrasada. Es la misma garantía de
//    "si una semana se llena todo se va moviendo hacia la siguiente" que
//    pedido el usuario, pero mirando el acumulado real por fecha, no una
//    cuenta semana a semana que ya "gastó" la capacidad en adelantar otra cosa.
//    Se calcula igual sin importar el modo (ver _pendFundirCalModo) -- es una
//    pregunta aparte de cómo se MUESTRA "necesarias" en los otros dos puntos.
// 2) "necesarias" en modo "sugerido" (el de siempre) es el kg que el
//    algoritmo (_pendFundirCargarSecuenciaColadas) propuso de verdad fundir
//    esa semana, dividido _pendFundirCampanaKg() -- NO una simulación de
//    capacidad en paralelo (lo que hacía antes, adelantando/postergando con
//    una "bolsa"), y tampoco una cuenta de días enteros (lo que hacía hasta
//    hace un momento): un día de colada que no llega a los 3000kg (el
//    último de un ciclo, con lo que quedaba) se ve como fracción, igual que
//    en modo "vencimiento" (pedido explícito del usuario, "que muestre las
//    cantidades con su decimal cuando no se complete 3000kg"). Es la misma
//    cuenta por construcción que el número de los tags "Sugerido: colada"
//    que se ven en la grilla para esos mismos días.
// 3) "necesarias" en modo "vencimiento" ignora la secuencia sugerida -- ver
//    el primer `if` del cuerpo, más abajo.
//
// Muta cada bloque in-place (agrega `.necesarias`/`.atrasado`) y también
// devuelve el array.
function _pendFundirSimularSemanas(bloques) {
  const tam = _pendFundirCampanaKg();
  const diasConfigurados = _pendFundirDiasFundicionSemanaValor();

  let cumDemanda = 0, cumCapacidad = 0;
  for (const b of bloques) {
    b.noLaborables = _pendFundirNoLaborablesEntreSemana(b.desde, b.hasta);
    // Los días configurados son un cupo que puede repartirse dentro de la semana.
    b.diasHabiles = Math.max(0, _PEND_FUNDIR_DIAS_HABILES_SEMANA - b.noLaborables);
    const diasDisponibles = Math.min(diasConfigurados, b.diasHabiles);
    b.capacidad = Math.floor(diasDisponibles / _PEND_FUNDIR_DIAS_POR_CAMPANA);
    cumDemanda += b.kgFresco;
    cumCapacidad += b.capacidad * tam;
    b.demandaAcumulada = cumDemanda;
    b.capacidadAcumulada = cumCapacidad;
    b.deficitKg = Math.max(0, cumDemanda - cumCapacidad);
    b.atrasado = b.deficitKg >= 0.01;
    b.diasConfigurados = diasConfigurados;
    b.kgPorCampana = tam;
  }

  // Modo "vencimiento" (ver _pendFundirCalModo): la columna no plantea un
  // plan de capacidad adelantando/postergando entre semanas -- dice
  // literalmente cuántos grupos de _pendFundirCampanaKg() vencen ESA
  // semana, sin redondear para arriba ni tope de capacidad (6000kg -> 2,
  // 4500kg -> 1,5, pedido explícito del usuario). ".atrasado" se deja
  // calculado igual que siempre (pregunta estructural aparte, ver el
  // comentario grande de esta función) para no perder el aviso.
  if (_pendFundirCalModo === 'vencimiento') {
    for (const b of bloques) b.necesarias = b.kgFresco / tam;
    return bloques;
  }

  // _renderPendFundirCalendario ya esperó a que _pendFundirSecuenciaColadas
  // esté resuelta antes de llegar hasta acá (ver ese punto de entrada) -- el
  // `|| []` es solo defensivo.
  for (const b of bloques) b.necesarias = _pendFundirCargaSugerida(b.desde, b.hasta) / tam;
  return bloques;
}

function _pendFundirColadasEnRango(desde, hasta) {
  return (_pendFundirSecuenciaColadas || []).filter(c => c.fechaColada >= desde && c.fechaColada <= hasta);
}

function _pendFundirCargaSugerida(desde, hasta) {
  return _pendFundirColadasEnRango(desde, hasta)
    .reduce((kg, ciclo) => kg + ciclo.divisiones.reduce((s, div) => s + (div.kg || 0), 0), 0);
}

// Demanda de fundición por día hábil. El saldo vencido entra en el primer
// día hábil y los tres avisos usan estas mismas fechas para evaluar capacidad.
function _pendFundirKgPorFechaYVencido(dias) {
  const hoyStr = _fechaISO(new Date());
  const porFechaEfectiva = _pendFundirAgruparPorFechaEfectiva(dias || (_pendFundirCalData && _pendFundirCalData.dias) || []);
  const kgPorFecha = new Map();
  for (const [fecha, d] of porFechaEfectiva) {
    kgPorFecha.set(fecha, (d.inicial.kg_pendientes || 0) + (d.programado.kg_pendientes || 0));
  }
  return { hoyStr, kgPorFecha };
}

// Lunes de la semana real (ISO, lunes a domingo) de una fecha, como clave
// 'YYYY-MM-DD' -- usado por la vista mensual en vez de los bloques fijos de
// la anual porque sus filas son semanas de calendario de verdad. Agrupar por
// el lunes (en vez de por el primer día que muestra la grilla) funciona
// igual si la semana empieza domingo o lunes (_pendFundirSemanaInicio, ver
// Opciones): con esas dos únicas opciones, lunes-a-viernes nunca queda
// partido entre dos filas -- "empieza domingo" solo corre el lunes un
// puesto a la derecha dentro de la MISMA fila, nunca a la fila siguiente.
function _pendFundirClaveSemanaISO(fechaStr) {
  const [y, m, d] = fechaStr.split('-').map(Number);
  const date = new Date(y, m - 1, d);
  const dow = date.getDay(); // 0=domingo..6=sábado
  const diffAlLunes = dow === 0 ? -6 : 1 - dow;
  return _fechaISO(new Date(y, m - 1, d + diffAlLunes));
}

// Evalúa la capacidad acumulada por semana ISO desde hoy, incluso al cruzar
// de mes o año. Cada vista muestra los avisos de ese mismo cálculo.
function _pendFundirPlanSemanalHasta(hastaStr, dias = _pendFundirCalData?.dias, meses = _pendFundirCalData?.meses) {
  if (!dias) return new Map();
  const { hoyStr, kgPorFecha } = _pendFundirKgPorFechaYVencido(dias);
  const resultado = new Map();
  if (hastaStr < hoyStr) return resultado; // mes totalmente en el pasado -- nada que planificar
  let fechaTope = hastaStr;
  for (const fecha of kgPorFecha.keys()) if (fecha > fechaTope) fechaTope = fecha;

  const bloques = [];
  let cursor = _pendFundirClaveSemanaISO(hoyStr);
  while (cursor <= fechaTope) {
    const [y, m, d] = cursor.split('-').map(Number);
    const finSemana = _fechaISO(new Date(y, m - 1, d + 6));
    const desdeStr = cursor < hoyStr ? hoyStr : cursor;
    let kgFresco = 0;
    for (const [fecha, kg] of kgPorFecha) if (fecha >= desdeStr && fecha <= finSemana) kgFresco += kg;
    // Rango completo de la semana (lunes a domingo), no recortado a partir
    // de hoy -- ver el mismo comentario en _pendFundirCalAgruparAnual.
    bloques.push({ clave: cursor, kgFresco, desde: cursor, hasta: finSemana, meses });
    cursor = _fechaISO(new Date(y, m - 1, d + 7));
  }
  _pendFundirSimularSemanas(bloques);
  for (const b of bloques) if (b.clave <= hastaStr) resultado.set(b.clave, b);
  return resultado;
}

function _pendFundirHorizonteAlertas() {
  const fin = new Date();
  fin.setDate(fin.getDate() + 60);
  return _fechaISO(fin);
}

async function _pendFundirCargarConfiguracionAlertas() {
  const añoHoy = new Date().getFullYear();
  const [horno, diasFundicion] = await Promise.all([
    api('/api/horno/kg'),
    api('/api/fundicion/dias_semana'),
    _pendFundirAsegurarFeriados(añoHoy),
    _pendFundirAsegurarFeriados(añoHoy + 1),
  ]);
  _pendFundirSetHornoKg(horno.kg);
  _pendFundirSetDiasFundicionSemana(diasFundicion.dias);
}

async function _pendFundirCargarAlertas(meses) {
  try {
    const [calendario] = await Promise.all([
      api('/api/dashboard/pendiente_fundir/calendario?' + _pendFundirQS({ meses })),
      _pendFundirCargarConfiguracionAlertas(),
    ]);
    const plan = _pendFundirPlanSemanalHasta(_pendFundirHorizonteAlertas(), calendario.dias, meses);
    return _pendFundirAlertasHtml(calendario.dias, plan, meses);
  } catch (e) { return ''; }
}

// Cada mes muestra las mismas semanas completas que el calendario mensual.
// El total del mes cuenta solo las fechas que pertenecen a ese mes.
function _pendFundirCalAgruparAnual(año, planSemanal) {
  const verVencimiento = _pendFundirCalModo === 'vencimiento';
  const porFecha = _pendFundirAgruparPorFechaEfectiva(_pendFundirCalData.dias, verVencimiento);
  if (!verVencimiento) _pendFundirMoverPorFechaEfectiva(porFecha, _pendFundirSecuenciaColadas);
  const fundidas = verVencimiento ? _pendFundirFundidoPorFechaLiteral(_pendFundirCalData.dias) : null;
  const entregadas = verVencimiento ? _pendFundirCalData.entregadas : null;
  const tam = _pendFundirCampanaKg();
  const plan = _pendFundirPlanDelMes(_pendFundirDiasDelMes(año, 11), porFecha, planSemanal);

  function acumular(seg, raw) {
    const valores = _pendFundirCalNormSeg(raw);
    for (const campo of Object.keys(valores)) seg[campo] += valores[campo];
  }

  return _CAL_MESES.map((_, mes) => {
    const fechas = _pendFundirDiasDelMes(año, mes);
    const semanas = [];
    let kgMes = 0;
    for (let i = 0; i < fechas.length; i += 7) {
      const desde = fechas[i];
      const hasta = fechas[i + 6];
      const rangoFundiciones = _pendFundirRangoFundicionesSemana(fechas[i + 3]);
      const info = plan.get(rangoFundiciones.desde);
      const sem = {
        desde, hasta, rangoFundiciones,
        inicial: _pendFundirCalNormSeg(), programado: _pendFundirCalNormSeg(),
        fundido: _pendFundirCalNormSeg(), entregado: _pendFundirCalNormSeg(),
        alerta: info?.atrasado ? info : null,
        necesarias: info?.necesarias || 0,
      };
      for (const fecha of fechas.slice(i, i + 7)) {
        const fechaStr = _fechaISO(fecha);
        const dia = porFecha.get(fechaStr);
        if (dia) {
          acumular(sem.inicial, dia.inicial);
          acumular(sem.programado, dia.programado);
          if (fecha.getMonth() === mes) kgMes += dia.inicial.kg_pendientes + dia.programado.kg_pendientes;
        }
        acumular(sem.fundido, fundidas?.get(fechaStr));
        acumular(sem.entregado, entregadas?.[fechaStr]);
      }
      sem.vencido = !!(sem.inicial.vencidas || sem.programado.vencidas);
      semanas.push(sem);
    }
    const primeraFecha = _fechaISO(new Date(año, mes, 1));
    const ultimaFecha = _fechaISO(new Date(año, mes + 1, 0));
    return {
      semanas,
      rangoFundiciones: { desde: primeraFecha, hasta: ultimaFecha },
      vencido: semanas.some(sem => sem.vencido),
      alerta: semanas.find(sem => sem.alerta)?.alerta,
      totalNecesarias: (verVencimiento ? kgMes : _pendFundirCargaSugerida(primeraFecha, ultimaFecha)) / tam,
    };
  });
}

function _pendFundirRangoSemanaHtml(sem) {
  const etiqueta = fecha => String(fecha.getDate()).padStart(2, '0') + '/' + String(fecha.getMonth() + 1).padStart(2, '0');
  return `<span title="Del ${fmtFechaCorta(sem.desde)} al ${fmtFechaCorta(sem.hasta)}">${etiqueta(sem.desde)}–<wbr>${etiqueta(sem.hasta)}</span>`;
}

function _renderPendFundirCalendarioAnual(el) {
  const verVencimiento = _pendFundirCalModo === 'vencimiento';
  const año = _pendFundirCalCursor.getFullYear();
  const finAño = año + '-12-31';
  const finAlertas = _pendFundirHorizonteAlertas();
  const plan = _pendFundirPlanSemanalHasta(finAño > finAlertas ? finAño : finAlertas);
  const meses = _pendFundirCalAgruparAnual(año, plan);

  const celdas = _CAL_MESES.map((nombre, i) => {
    const mesInfo = meses[i];
    const tieneDatos = mesInfo.alerta || mesInfo.semanas.some(sem => sem.inicial.ots || sem.programado.ots || sem.fundido.ots || sem.entregado.ots) || mesInfo.totalNecesarias > 0;
    const filas = mesInfo.semanas.map((sem) => {
      const fechas = [_fechaISO(sem.desde), _fechaISO(sem.hasta)];
      const necCelda = _pendFundirBotonFundiciones(sem.necesarias, sem.rangoFundiciones, 'Fundiciones de la semana')
        + (sem.alerta ? _pendFundirBotonAlerta(sem.alerta, '&#9888;', 'cal-aviso-atraso', 'Ver motivo del atraso previsto') : '');
      return `<tr class="${sem.vencido ? 'cal-semana-vencida' : ''}${sem.alerta ? ' cal-semana-atrasada' : ''}">
        <td class="cal-mes-td-sem">${_pendFundirRangoSemanaHtml(sem)}</td>
        <td><div class="cal-mes-td-badges">${_pendFundirCalBadgeHtml(sem.inicial, 'cal-ini', 'Inicial', 'OT', fechas)}</div></td>
        <td><div class="cal-mes-td-badges">${_pendFundirCalBadgeHtml(sem.programado, 'cal-prog', 'Programado', 'OT', fechas)}</div></td>
        ${verVencimiento ? `
          <td><div class="cal-mes-td-badges">${_pendFundirCalBadgeHtml(sem.fundido, 'cal-fund', 'Fundido')}</div></td>
          <td><div class="cal-mes-td-badges">${_pendFundirCalBadgeHtml(sem.entregado, 'cal-ent', 'Entregadas')}</div></td>` : ''}
        <td style="text-align:center">${necCelda}</td>
      </tr>`;
    }).join('');
    const tabla = tieneDatos ? `<table class="cal-mes-tabla">
      <thead><tr><th>Sem.</th><th>Inicial</th><th>Programado</th>${verVencimiento ? '<th>Fundido</th><th>Entregadas</th>' : ''}<th>Fundiciones por semana</th></tr></thead>
      <tbody>${filas}</tbody>
      ${mesInfo.totalNecesarias > 0 ? `<tfoot><tr class="cal-mes-total">
        <td colspan="${verVencimiento ? 6 : 4}" title="Cuenta únicamente los días de este mes">${_pendFundirBotonFundiciones(
          mesInfo.totalNecesarias, mesInfo.rangoFundiciones, 'Total de ' + nombre.toLowerCase(),
          `Total de ${nombre.toLowerCase()} · ${_pendFundirFmtNecesarias(mesInfo.totalNecesarias)} fundiciones`
        )}</td>
      </tr></tfoot>` : ''}
    </table>` : '<div class="cal-mes-vacio">&mdash;</div>';
    return `<div class="cal-mes-celda${mesInfo.vencido ? ' cal-vencida' : ''}" onclick="_pendFundirCalIrAMes(${i})">
      <div class="cal-mes-nombre">${nombre}${mesInfo.alerta ? _pendFundirBotonAlerta(mesInfo.alerta, '&#9888; Riesgo de atraso', 'cal-aviso-atraso', 'Ver motivo del atraso previsto') : ''}</div>
      ${tabla}
    </div>`;
  }).join('');

  el.innerHTML = `
    <div style="display:flex;align-items:center;justify-content:center;gap:14px;margin-bottom:10px">
      <button class="page-btn" style="padding:3px 10px" onclick="_pendFundirCalCambiarPeriodo(-1)">&#8249;</button>
      <span style="font-size:13px;font-weight:600;min-width:150px;text-align:center">${año}</span>
      <button class="page-btn" style="padding:3px 10px" onclick="_pendFundirCalCambiarPeriodo(1)">&#8250;</button>
      ${_pendFundirCalVistaBtnsHtml()}
      ${_pendFundirCalModoBtnsHtml()}
      ${_pendFundirCalImprimirBtnHtml()}
    </div>
    ${_pendFundirAlertasHtml(_pendFundirCalData.dias, plan, _pendFundirCalData.meses)}
    <div class="cal-anual-grid">${celdas}</div>
    <div style="font-size:10px;color:var(--muted);margin-top:6px">${verVencimiento
      ? `La columna "Fundiciones" dice cu&aacute;ntos grupos de ${fmtKg(_pendFundirCampanaKg())} vencen esa semana (kg que vence / ${fmtKg(_pendFundirCampanaKg())}, sin redondear).`
      : 'La columna "Fundiciones" dice cu&aacute;ntas veces hay que fundir esa semana para que nada cruce su fecha de entrega sin fundirse (lo vencido se suma entero a la primera semana accionable, acotado por la capacidad semanal configurada abajo).'}</div>
    ${_pendFundirCalConfigHtml()}
    ${_pendFundirCalSinFechaHtml()}`;
}

function _pendFundirCalAbrirDia(fechaStr) {
  const [y, m, d] = fechaStr.split('-');
  const verVencimiento = _pendFundirCalModo === 'vencimiento';
  const fechas = verVencimiento ? [fechaStr] : _pendFundirFechasQueMapeanA(fechaStr);
  const sufijo = fechas.length > 1 ? ' (incluye días no laborables y/o vencidos corridos a este)' : '';
  const fechaEntregadas = verVencimiento && _pendFundirCalData.entregadas?.[fechaStr]
    ? fechaStr : null;
  return _abrirPendFundirDetalle(`Fecha de entrega — ${d}/${m}/${y}${sufijo}`, { fecha: fechas, fechaEntregadas });
}

// Adapta una fila de Vencidos/Próximos (la que trae _agruparPorMaterial en
// cada "parte") a la forma que espera _renderPendFundirDetalle -- no son los
// mismos nombres de campo que /api/dashboard/pendiente_fundir/detalle
// (ésta no tiene precio cargado, por eso pesos_pendientes queda en null).
function _pendFundirFilaComoDetalle(parte) {
  const r = parte.row;
  return {
    ot_id: r.ot_id,
    estado: r.ot_estado_cod,
    estado_label: r.ot_estado,
    nombrepieza: r.nombrepieza,
    material: r.material,
    codigo_material: r.codigo_material,
    codigo_cliente: r.códigocliente,
    cliente_nombre: r.cliente_nombre,
    pendientes: parte.piezas,
    kg_pendientes: parte.kg,
    sin_peso: parte.sinPeso,
    pesos_pendientes: null,
    fechaprevista: r.fecha_entrega,
  };
}

function _pendFundirFilasColadas(ciclos) {
  const filas = new Map();
  for (const parte of _pendFundirMovimientosEfectivos(ciclos)) {
    if (!filas.has(parte.otId)) {
      filas.set(parte.otId, { ..._pendFundirFilaComoDetalle(parte), pendientes: 0, kg_pendientes: 0, fechas_colada_sugerida: [] });
    }
    const fila = filas.get(parte.otId);
    fila.pendientes += parte.piezas;
    fila.kg_pendientes += parte.kg;
    if (!fila.fechas_colada_sugerida.includes(parte.fechaDestino)) fila.fechas_colada_sugerida.push(parte.fechaDestino);
  }
  return [...filas.values()];
}

function _pendFundirFilasColada(ciclo) {
  return _pendFundirFilasColadas([ciclo]);
}

function _pendFundirCalAbrirDiaSugerido(fechaStr) {
  const ciclo = (_pendFundirSecuenciaColadas || []).find(c => c.fechaColada === fechaStr);
  if (!ciclo) return;
  const [y, m, d] = fechaStr.split('-');
  return _abrirPendFundirDetalle(`Sugerido para fundir — ${d}/${m}/${y}`, { filas: _pendFundirFilasColada(ciclo) });
}

function _pendFundirAbrirFundiciones(event, boton) {
  event.stopPropagation();
  const { desde, hasta, alcance, necesarias, modo, meses, kgPorCampana } = JSON.parse(boton.dataset.fundiciones);
  const titulo = `${alcance} · ${fmtFechaCorta(desde)} al ${fmtFechaCorta(hasta)}`;
  const resumen = `${_pendFundirFmtNecesarias(necesarias)} fundiciones · ${fmtKg(necesarias * kgPorCampana)} ÷ ${fmtKg(kgPorCampana)} por fundición`;
  if (modo === 'sugerido') {
    return _abrirPendFundirDetalle(titulo, { resumen, filas: _pendFundirFilasColadas(_pendFundirColadasEnRango(desde, hasta)) });
  }
  return _abrirPendFundirDetalle(titulo, {
    resumen,
    cargarFilas: async () => {
      const filas = await api('/api/dashboard/pendiente_fundir/detalle?' + _pendFundirQS({
        meses, por_calendario: true, fecha_desde: desde, fecha_hasta: hasta,
      }));
      return filas.filter(r => _pendFundirCampoDeEstado((r.estado || '').toUpperCase()));
    },
  });
}

// Un segmento como pill solida (fondo de color, texto blanco) para la hoja
// impresa -- los badges semitransparentes de pantalla se ven lavados sobre
// papel blanco. Mismo split resto/Batiplane que en pantalla.
function _pendFundirImpPill(seg, colorResto, colorBat, unidad = 'OT') {
  if (!seg || !seg.ots) return '';
  const pill = (n, kg, color) => `<span style="display:inline-block;background:${color};color:#fff;border-radius:3px;
    padding:1px 5px;margin:1px 3px 1px 0;font-size:10px;font-weight:700;white-space:nowrap">${fmt(n)} ${unidad} &middot; ${fmtKg(kg)}</span>`;
  const restoOts = seg.ots - seg.batOts, restoKg = seg.kg - seg.batKg;
  return (restoOts > 0 ? pill(restoOts, restoKg, colorResto) : '')
    + (seg.batOts > 0 ? pill(seg.batOts, seg.batKg, colorBat) : '');
}

// Vista anual impresa: una tabla Sem./Programado/Fundido por mes, igual que
// en pantalla -- los meses sin ninguna semana con datos no se imprimen.
function _imprimirCalendarioAnualHtml(año) {
  const verVencimiento = _pendFundirCalModo === 'vencimiento';
  const plan = _pendFundirPlanSemanalHasta(_fechaISO(_pendFundirDiasDelMes(año, 11).at(-1)));
  const meses = _pendFundirCalAgruparAnual(año, plan);
  return _CAL_MESES.map((nombre, i) => {
    const mesInfo = meses[i];
    const tieneDatos = mesInfo.alerta || mesInfo.semanas.some(sem => sem.inicial.ots || sem.programado.ots || sem.fundido.ots || sem.entregado.ots);
    if (!tieneDatos) return '';
    const filas = mesInfo.semanas.map((sem) => `<tr>
        <td style="font-weight:${sem.vencido ? '700' : '400'};color:${sem.vencido ? '#c62828' : '#333'}">${_pendFundirRangoSemanaHtml(sem)}${sem.vencido ? ' &#9888;' : ''}</td>
        <td>${_pendFundirImpPill(sem.programado, _COLOR_PROGRAMADO_PRINT, _COLOR_PROGRAMADO_BATIPLANE_PRINT)}</td>
        ${verVencimiento ? `
          <td>${_pendFundirImpPill(sem.fundido, _COLOR_FUNDIDO_PRINT, _COLOR_FUNDIDO_BATIPLANE_PRINT)}</td>
          <td>${_pendFundirImpPill(sem.entregado, _COLOR_ENTREGADO_PRINT, _COLOR_ENTREGADO_BATIPLANE_PRINT)}</td>` : ''}
        <td>${_pendFundirFmtNecesarias(sem.necesarias)}${sem.alerta ? ' &#9888;' : ''}</td>
      </tr>`).join('');
    return `<div class="p-mes">
      <h3>${nombre}${mesInfo.vencido ? ' <span style="color:#c62828;font-size:11px">&#9888; vencido</span>' : ''}</h3>
      <table><thead><tr><th style="width:50px">Sem.</th><th>Programado</th>${verVencimiento ? '<th>Fundido</th><th>Entregadas</th>' : ''}<th>Fundiciones por semana</th></tr></thead>
      <tbody>${filas}</tbody>
      ${mesInfo.totalNecesarias > 0 ? `<tfoot><tr><td colspan="${verVencimiento ? 5 : 3}" style="text-align:right;font-weight:700">Total de ${nombre.toLowerCase()} · ${_pendFundirFmtNecesarias(mesInfo.totalNecesarias)} fundiciones</td></tr></tfoot>` : ''}
      </table>
    </div>`;
  }).filter(Boolean).join('');
}

// La impresión usa el mismo rango y los mismos totales semanales que la grilla.
function _imprimirCalendarioMensualHtml(año, mes) {
  const verVencimiento = _pendFundirCalModo === 'vencimiento';
  const porFecha = _pendFundirAgruparPorFechaEfectiva(_pendFundirCalData.dias, verVencimiento);
  if (!verVencimiento) _pendFundirMoverPorFechaEfectiva(porFecha, _pendFundirSecuenciaColadas);
  const fundidas = verVencimiento ? _pendFundirFundidoPorFechaLiteral(_pendFundirCalData.dias) : null;
  const entregadas = verVencimiento ? _pendFundirCalData.entregadas : null;
  const dias = _pendFundirDiasDelMes(año, mes);
  const plan = _pendFundirPlanDelMes(dias, porFecha);
  const semanas = [];
  let totalSemanas = 0;
  for (let i = 0; i < dias.length; i += 7) {
    const celdas = dias.slice(i, i + 7).map(fecha => {
      const fechaStr = _fechaISO(fecha);
      const fueraMes = fecha.getMonth() !== mes;
      const dia = porFecha.get(fechaStr);
      const vencido = dia?.inicial.vencidas || dia?.programado.vencidas;
      const etiqueta = fueraMes ? fecha.getDate() + ' ' + _CAL_MESES[fecha.getMonth()].slice(0, 3).toLowerCase() : fecha.getDate();
      return `<td class="p-cal-celda${fueraMes ? ' p-cal-fuera-mes' : ''}" data-fecha="${fechaStr}">
        <div style="font-weight:700;color:${vencido ? '#c62828' : '#333'};font-size:11px">${etiqueta}${vencido ? ' &#9888;' : ''}</div>
        ${_pendFundirImpPill(_pendFundirCalNormSeg(dia?.inicial), _COLOR_INICIAL_PRINT, _COLOR_INICIAL_BATIPLANE_PRINT)}
        ${_pendFundirImpPill(_pendFundirCalNormSeg(dia?.programado), _COLOR_PROGRAMADO_PRINT, _COLOR_PROGRAMADO_BATIPLANE_PRINT)}
        ${_pendFundirImpPill(_pendFundirCalNormSeg(fundidas?.get(fechaStr)), _COLOR_FUNDIDO_PRINT, _COLOR_FUNDIDO_BATIPLANE_PRINT)}
        ${_pendFundirImpPill(_pendFundirCalNormSeg(entregadas?.[fechaStr]), _COLOR_ENTREGADO_PRINT, _COLOR_ENTREGADO_BATIPLANE_PRINT, 'entregadas')}
      </td>`;
    });
    const semana = plan.get(_pendFundirClaveSemanaISO(_fechaISO(dias[i + 3])));
    const necesarias = semana?.necesarias || 0;
    totalSemanas += necesarias;
    semanas.push(`<tr>${celdas.join('')}<td class="p-cal-fundiciones">${_pendFundirFmtNecesarias(necesarias)}${semana?.atrasado ? ' &#9888;' : ''}</td></tr>`);
  }

  return `<table class="p-cal-grid">
    <thead><tr>${_pendFundirDiasSemanaOrdenadas().map(d => `<th>${d}</th>`).join('')}<th>Fundiciones por semana</th></tr></thead>
    <tbody>${semanas.join('')}</tbody>
    <tfoot><tr><th colspan="7">Total de las semanas visibles</th><th>${_pendFundirFmtNecesarias(totalSemanas)}</th></tr></tfoot>
  </table>`;
}

function _imprimirPendFundirCalendario() {
  if (!_pendFundirCalData) { alert('Esperá a que termine de cargar el calendario.'); return; }
  const now = fmtFechaHora(new Date(), true);
  const año = _pendFundirCalCursor.getFullYear();
  const esAnual = _pendFundirCalVista === 'año';
  const titulo = esAnual ? `Calendario ${año}` : `Calendario ${_CAL_MESES[_pendFundirCalCursor.getMonth()]} ${año}`;
  const cuerpo = esAnual
    ? `<div class="p-anual">${_imprimirCalendarioAnualHtml(año)}</div>`
    : _imprimirCalendarioMensualHtml(año, _pendFundirCalCursor.getMonth());

  const w = window.open('', '_blank', 'width=1000,height=750,scrollbars=yes');
  if (!w) { alert('Permitir ventanas emergentes para usar esta función.'); return; }
  w.document.open();
  w.document.write(`<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8">
<title>${titulo}</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:system-ui,-apple-system,sans-serif;color:#111;background:#fff;padding:24px 28px}
h1{font-size:17px;font-weight:700;color:#333;margin-bottom:3px}
.period{font-size:11px;color:#888;margin-bottom:16px}
.print-date{font-size:16px;color:#000;font-weight:700}
.p-anual{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}
.p-mes{border:1px solid #ddd;border-radius:6px;padding:8px;break-inside:avoid}
.p-mes h3{font-size:13px;margin-bottom:6px}
.p-mes table, .p-cal-grid{width:100%;border-collapse:collapse}
.p-mes th, .p-cal-grid th{text-align:left;font-size:9px;text-transform:uppercase;letter-spacing:.03em;color:#888;
  border-bottom:1px solid #ccc;padding:2px 4px}
.p-mes td{padding:3px 4px;border-bottom:1px solid #eee;vertical-align:top;font-size:11px}
.p-cal-grid th{text-align:center;padding:4px}
.p-cal-grid td{border:1px solid #eee;vertical-align:top;padding:4px;height:70px;width:12.5%}
.p-cal-fuera-mes{background:#f4f4f4}
.p-cal-grid td.p-cal-fundiciones{text-align:center;vertical-align:middle;font-weight:700}
.p-cal-grid tfoot th{font-size:11px;text-transform:none;color:#222;background:#eee;border-top:2px solid #ccc}
.p-cal-grid tfoot th:first-child{text-align:right}
.p-cal-celda span{white-space:normal!important}
@media print{body{padding:0}@page{margin:12mm;size:A4 ${esAnual ? 'landscape' : 'portrait'}}}
</style></head><body>
<h1>${titulo}</h1>
<div class="period"><span class="print-date">Impreso: ${now}</span></div>
${cuerpo}
</body></html>`);
  w.document.close();
  setTimeout(() => w.print(), 500);
}

// ── Modal de detalle: lista de OTs detras de una barra (codigo+estado) o de
// un dia de calendario (fecha, sin estado -- trae Programadas y Fundidas
// juntas, cada fila con la suya) -- mismo endpoint para los dos casos. Mismo
// modal (y mismo mecanismo de _trabajo_oculto que ya usa Cargar moldeo) para
// "OT trabadas" (_abrirPendFundirTrabadasModal, más abajo) -- "olvidadas" y
// "ocultas" son la MISMA lista vista en dos momentos (candidata a ocultar /
// ya oculta), así que van juntas en un solo botón y un solo modal en vez de
// dos por separado -- tenerlas aparte confundía más de lo que aclaraba.
let _pendFundirDetalleRows = [];
let _pendFundirDetalleTitulo = 'OTs';
let _pendFundirDetalleResumen = '';
let _pendFundirDetalleVersion = 0;
// 'detalle' (clic en una barra o un día -- columnas de kg/$/pendientes) |
// 'trabadas' (olvidadas + ocultas combinado, sin esas columnas) -- decide
// qué hace _pendFundirOcultarOT/_pendFundirRestaurarOT al terminar.
let _pendFundirModalTipo = 'detalle';

async function _abrirPendFundirDetalle(titulo, filtros) {
  const { filas, fechaEntregadas, cargarFilas, resumen = '', ...filtrosBackend } = filtros;
  const version = ++_pendFundirDetalleVersion;
  const modal = $id('pend-fundir-detalle-modal');
  const body = $id('pend-fundir-detalle-modal-body');
  const tituloEl = $id('pend-fundir-detalle-titulo');
  const imprimirBtn = $id('pend-fundir-detalle-imprimir');
  _pendFundirDetalleTitulo = titulo || 'OTs';
  _pendFundirDetalleResumen = resumen;
  _pendFundirDetalleRows = [];
  _pendFundirModalTipo = 'detalle';
  if (tituloEl) tituloEl.textContent = titulo;
  if (imprimirBtn) imprimirBtn.disabled = true;
  if (modal) modal.classList.add('open');

  if (filas) {
    _pendFundirDetalleRows = filas;
    _renderPendFundirDetalle();
    return;
  }

  if (body) body.innerHTML = '<div class="loading">Cargando...</div>';

  // filtros.fecha puede venir como array (varios días no laborables y/o
  // vencidos que corrieron al mismo día hábil, ver _pendFundirCalAbrirDia)
  // -- se pide cada fecha por separado (el endpoint solo acepta una) y se
  // juntan. La primera es siempre la fecha propia de la celda tocada
  // (_pendFundirFechasQueMapeanA la pone primero); las demás son las que se
  // corrieron hasta acá. Fundido NO se corre (ver _pendFundirAgruparPorFechaEfectiva
  // -- "los fundidos no es necesario correrlos") así que de esas fechas
  // extra solo suman Inicial/Programado, nunca Fundido -- si no, la lista
  // traía más Fundido del que la celda en pantalla realmente agrega.
  const esSugerido = _pendFundirCalModo !== 'vencimiento';
  let rows;
  try {
    if (cargarFilas) {
      rows = await cargarFilas();
    } else if (Array.isArray(filtrosBackend.fecha)) {
      const { fecha: fechas, ...resto } = filtrosBackend;
      const entregadas = fechaEntregadas
        ? api('/api/dashboard/pendiente_fundir/detalle?' + _pendFundirQS({
            meses: _pendFundirMeses, fecha: fechaEntregadas, solo_entregadas: true,
          }))
        : Promise.resolve([]);
      const [filasEntregadas, propia, ...extras] = await Promise.all([
        entregadas,
        ...fechas.map(fecha =>
          api('/api/dashboard/pendiente_fundir/detalle?' + _pendFundirQS({ ...resto, meses: _pendFundirMeses, fecha }))
        ),
      ]);
      rows = propia.concat(...extras.map(filas => filas.filter(r => r.estado !== 'F')), filasEntregadas);
    } else {
      rows = await api('/api/dashboard/pendiente_fundir/detalle?' + _pendFundirQS({ meses: _pendFundirMeses, ...filtrosBackend }));
    }
  } catch (e) {
    if (body && version === _pendFundirDetalleVersion) body.innerHTML = '<div class="empty">No se pudo cargar</div>';
    return;
  }
  if (version !== _pendFundirDetalleVersion) return;

  // Lo que la secuencia de coladas sugeridas ya se llevó de este día a su
  // propio día de colada (ver _pendFundirMoverPorFechaEfectiva, que ya le
  // restó el kg al badge de ESTA celda) no vuelve a aparecer en su lista de
  // origen -- si no, el badge (restado) y esta lista (sin filtrar) mostrarían
  // números distintos para la misma celda. Solo aplica a un clic de fecha
  // (_pendFundirCalAbrirDia) -- un clic de barra por código/estado no es una
  // celda del calendario, esas OT no se "mueven" ahí.
  // Y solo en modo "sugerido": _pendFundirSecuenciaColadas queda cargada en
  // caché aunque se esté viendo "por vencimiento" (el dispatcher la pide
  // igual, por si se vuelve a sugerido), así que sin este chequeo de modo
  // esta resta se aplicaba SIEMPRE -- en vencimiento, donde el badge muestra
  // el total literal sin ninguna resta, le sacaba de la lista justo las OT
  // "Programado" que la secuencia real ya asignó a algún día de colada,
  // aunque en este modo nunca se "movieron" de su fecha de vencimiento.
  if (filtrosBackend.fecha && esSugerido) {
    const idsMovidas = _pendFundirOtIdsClaimedPorSecuencia();
    rows = rows.filter(r => (r.estado || '').toUpperCase() !== 'F' && !idsMovidas.has(r.ot_id));
  }

  _pendFundirDetalleRows = rows;
  _renderPendFundirDetalle();
}

function _otEstaVencida(fechaPrevista, estado) {
  return !!fechaPrevista && !['K', 'D', 'A', 'B'].includes((estado || '').toUpperCase())
    && fechaPrevista.slice(0, 10) < _fechaISO(new Date());
}

// Marca cada OT según su propia fecha de entrega real (no la de la celda
// donde terminó mostrándose, que puede estar corrida) -- pedido explícito
// del usuario: franja roja para la que todavía no venció pero cae en un día
// no laborable (se va a vencer porque no hay cómo fundirla justo ESE día,
// se corre sola) y punta negra para la que ya venció de verdad. Fundido no
// se marca (ya se fundió, no hay nada que "vencer").
function _pendFundirMarcaVencimientoOT(r) {
  if (!r.fechaprevista || r.estado === 'F' || r.entregada) return '';
  const fecha = r.fechaprevista.slice(0, 10);
  const hoyStr = _fechaISO(new Date());
  if (fecha < hoyStr) return 'vencida';
  if (!_pendFundirEsHabil(fecha)) return 'por-vencer';
  return '';
}

// Mismo look que otEstadoTag (index.html) -- un pill con el color de
// _OT_COLOR_LETRA, para que el estado de cada fila del detalle se vea igual
// que en Trabajos/Cargar moldeo en vez de texto plano sin color.
function _pendFundirEstadoTagHtml(codigo, label) {
  const color = _OT_COLOR_LETRA[codigo] || '#8b949e';
  return `<span class="tag" style="background:${color}22;color:${color};border:1px solid ${color}55">${_pendFundirEsc(label || codigo || '—')}</span>`;
}

function _pendFundirProgramadaSinPendientes(ot) {
  return !ot.entregada && (ot.estado || '').toUpperCase() === 'P' && ot.pendientes === 0;
}

function _pendFundirResumenDetalleHtml() {
  return _pendFundirDetalleResumen
    ? `<div class="pend-fundir-resumen-fundiciones">${_pendFundirEsc(_pendFundirDetalleResumen)}</div>`
    : '';
}

function _renderPendFundirDetalle() {
  const body = $id('pend-fundir-detalle-modal-body');
  if (!body) return;
  const rows = _pendFundirDetalleRows;
  const imprimirBtn = $id('pend-fundir-detalle-imprimir');
  if (imprimirBtn) imprimirBtn.disabled = !rows.length;
  const resumen = _pendFundirResumenDetalleHtml();
  if (!rows.length) {
    body.innerHTML = resumen + '<div class="empty">Sin OTs</div>';
    return;
  }

  const totalPz = rows.reduce((s, r) => s + (r.pendientes || 0), 0);
  const totalKg = rows.reduce((s, r) => s + (r.kg_pendientes || 0), 0);
  const totalPesos = rows.reduce((s, r) => s + (r.pesos_pendientes || 0), 0);
  body.innerHTML = `
    ${resumen}
    <div style="font-size:12px;color:var(--muted);margin-bottom:10px">
      ${fmt(rows.length)} OT${rows.length !== 1 ? 's' : ''} &middot; ${fmt(totalPz)} piezas &middot; ${fmtKg(totalKg)} &middot; ${fmtPesos(totalPesos)}
    </div>
    <div style="display:flex;gap:14px;font-size:10px;color:var(--muted);margin-bottom:8px;flex-wrap:wrap">
      <span><span class="pend-fundir-leyenda-punta pend-fundir-leyenda-rojo"></span> se va a vencer: cae en un d&iacute;a no laborable</span>
      <span><span class="pend-fundir-leyenda-punta pend-fundir-leyenda-negro"></span> ya venci&oacute;</span>
    </div>
    ${_pendFundirTablaDetalleHtml(rows)}`;
}

function _pendFundirAvisoListaSinPeso(rows) {
  const cantidad = new Set(rows.filter(r => r.sin_peso).map(r => r.ot_id)).size;
  if (!cantidad) return '';
  return `<div class="pend-fundir-alerta-sin-peso" role="status"><span aria-hidden="true">&#9888;</span> ${fmt(cantidad)} OT sin peso cargado</div>`;
}

function _pendFundirEtiquetaSinPeso() {
  return '<span class="pend-fundir-aviso-sin-peso" title="Peso unitario sin cargar"><span aria-hidden="true">&#9888;</span> Sin peso</span>';
}

function _pendFundirFechasColadaHtml(ot) {
  const fechas = ot.fechas_colada_sugerida || (ot.fecha_colada_sugerida ? [ot.fecha_colada_sugerida] : []);
  return fechas.map(fecha => _pendFundirEsc(fmtFechaCorta(fecha))).join('<br>');
}

function _pendFundirTablaDetalleHtml(rows, { esAlerta = false } = {}) {
  if (!rows.length) return '<div class="empty">Sin OT para esta alerta.</div>';
  const mostrarColada = rows.some(r => r.fechas_colada_sugerida?.length || r.fecha_colada_sugerida);
  const hayEntregadas = rows.some(r => r.entregada);
  const mostrarEstado = esAlerta || hayEntregadas || new Set(rows.map(r => r.estado)).size > 1;
  // Solo Inicial/Programado se pueden ocultar (misma regla que valida el
  // backend en POST /api/trabajos_ocultos) -- Fundido no ofrece el botón.
  const puedeOcultar = r => !r.entregada && (r.estado === 'I' || r.estado === 'P');

  return `
    ${_pendFundirAvisoListaSinPeso(rows)}
    <div class="tbl-wrap pend-fundir-tabla-ot">
      <table>
        <thead><tr>
          <th>OT</th>${mostrarEstado ? '<th>Estado</th>' : ''}<th>Pieza</th><th>Material</th><th>Cliente</th>
          <th style="text-align:right">${hayEntregadas ? 'Piezas' : 'Pend.'}</th><th style="text-align:right">Kg</th>${esAlerta ? '' : '<th style="text-align:right">$</th>'}<th>Entrega</th>
          ${mostrarColada ? '<th>Colada sugerida</th>' : ''}${esAlerta ? '' : '<th></th>'}
        </tr></thead>
        <tbody>${rows.map(r => {
          const marca = _pendFundirMarcaVencimientoOT(r);
          const clases = esAlerta ? [] : ['tr-link'];
          if (_pendFundirProgramadaSinPendientes(r)) clases.push('prod-ok');
          return `
          <tr${clases.length ? ` class="${clases.join(' ')}"` : ''}${esAlerta ? '' : ` onclick="closePendFundirDetalleModal();_pendFundirIrATrabajo(${Number(r.ot_id)})"`}>
            <td class="pend-fundir-td-ot${marca === 'vencida' ? ' pend-fundir-td-vencida' : marca === 'por-vencer' ? ' pend-fundir-ot-por-vencer' : ''}"><code style="color:${_OT_COLOR_LETRA[r.estado] || 'var(--accent)'}">${_pendFundirEsc(String(r.ot_id).padStart(6, '0'))}</code></td>
            ${mostrarEstado ? `<td>${_pendFundirEstadoTagHtml(r.entregada ? 'K' : r.estado, r.estado_label)}</td>` : ''}
            <td>${_pendFundirEsc(r.nombrepieza || '—')}</td>
            <td>${_pendFundirEsc(r.codigo_material || '—')}</td>
            <td>${_pendFundirEsc(r.cliente_nombre || '—')}${r.codigo_cliente === 'BA3' ? ' <span style="color:#7cc0f8;font-size:10px;font-weight:700">&#9679; Batiplane</span>' : ''}<div style="font-size:11px;color:var(--muted)">${_pendFundirEsc(r.codigo_cliente || '')}</div></td>
            <td style="text-align:right">${fmt(r.pendientes)}</td>
            <td style="text-align:right">${r.sin_peso
              ? _pendFundirEtiquetaSinPeso()
              : r.kg_pendientes != null ? fmtKg(r.kg_pendientes) : '—'}</td>
            ${esAlerta ? '' : `<td style="text-align:right">${r.pesos_pendientes != null ? fmtPesos(r.pesos_pendientes) : '—'}</td>`}
            <td class="pend-fundir-detalle-fecha" style="font-size:11px;color:var(--muted)">${fmtFechaCorta(r.fechaprevista)}</td>
            ${mostrarColada ? `<td class="pend-fundir-detalle-fecha">${_pendFundirFechasColadaHtml(r)}</td>` : ''}
            ${esAlerta ? '' : `<td style="text-align:right">${puedeOcultar(r)
              ? `<span onclick="event.stopPropagation();_pendFundirOcultarOT(${r.ot_id})" style="cursor:pointer;color:#e74c3c;font-weight:700;font-size:14px" title="Ocultar (OT trabada en Programado, corregir en Access)">&#10005;</span>`
              : ''}</td>`}
          </tr>`;
        }).join('')}
        </tbody>
      </table>
    </div>`;
}

// Refresca lo que esté visible ahora mismo (gráfico y, si corresponde,
// calendario) después de ocultar/restaurar una OT -- mismo criterio en los
// dos sentidos: no hace falta cerrar y reabrir la pantalla para ver el
// número actualizado. _pendFundirCalData se invalida (no solo se re-pide)
// porque togglePendFundirCal la reusa como cache si ya existe.
function _pendFundirRefrescarVista() {
  if (!_pendFundirIds) return;
  _renderPendienteFundirChart(_pendFundirIds.canvasId, _pendFundirIds.subtitleId, _pendFundirMeses, true);
}

// Ocultar/restaurar reusan exactamente el mecanismo de Cargar moldeo
// (_trabajo_oculto vía /api/trabajos_ocultos) -- es el mismo parche local
// para OT trabadas, ahora también disponible desde Pendiente de fundir.
// Ramifica según _pendFundirModalTipo porque el mismo botón "Ocultar" vive
// en dos modales distintos: el detalle de una barra/día (_renderPendFundirDetalle)
// y el combinado de OT trabadas (_renderPendFundirTrabadas).
async function _pendFundirOcultarOT(otId) {
  if (!confirm('¿Ocultar la OT ' + String(otId).padStart(6, '0') + ' de esta tabla?\n\nEs un parche local para OT trabadas en Programado -- no toca Access, pero se comparte con Cargar moldeo (ocultarla acá también la saca de ahí). Si alguien la corrige en Access y cambia de estado, se vuelve a mostrar sola -- también se puede revertir a mano desde "Ver OT ocultas".')) return;
  try { await api('/api/trabajos_ocultos/' + otId, { method: 'POST' }); }
  catch (e) { alert('No se pudo ocultar: ' + e.message); return; }
  if (_pendFundirModalTipo === 'trabadas') {
    const idx = _pendFundirOlvidadasRows.findIndex(r => r.ot_id === otId);
    if (idx >= 0) _pendFundirOlvidadasRows.splice(idx, 1);
    // Cant. pedido/producida (cadena de origen) se calcula en el backend --
    // no hay forma barata de aproximarlo acá, así que en vez de un objeto
    // optimista a medias se vuelve a pedir la lista entera (chica, no pasa
    // de un par de decenas de filas).
    try { _pendFundirOcultasRows = await api('/api/trabajos_ocultos'); }
    catch (e) { /* deja la lista anterior si falla */ }
    _renderPendFundirTrabadas();
  } else {
    _pendFundirDetalleRows = _pendFundirDetalleRows.filter(r => r.ot_id !== otId);
    _renderPendFundirDetalle();
  }
  _pendFundirRefrescarVista();
}

async function _pendFundirRestaurarOT(otId) {
  try { await api('/api/trabajos_ocultos/' + otId, { method: 'DELETE' }); }
  catch (e) { alert('No se pudo mostrar: ' + e.message); return; }
  _pendFundirOcultasRows = _pendFundirOcultasRows.filter(o => o.trabajo_id !== otId);
  _renderPendFundirTrabadas();
  _pendFundirRefrescarVista();
}

// "OT trabadas": un solo botón/modal para las dos caras de lo mismo --
// "olvidadas" (Programadas hace más de un mes, candidatas a ocultar) y
// "ocultas" (ya ocultas, candidatas a restaurar) son la misma lista vista
// en dos momentos, así que van juntas acá en vez de en dos modales separados
// que antes se veían (y eran) redundantes entre sí.
let _pendFundirOlvidadasRows = [];
let _pendFundirOcultasRows = [];

// "Cant. pedido / producida": pedido es lo que pedía ese ítem del pedido
// completo (ItemDetallePedido.cantidadpedida) -- no Trabajos.cantidad de la
// OT trabada, que solo tiene el resto que le faltaba a ESA punta de la
// cadena. Producida es la suma de cantidadproducida de TODA la cadena de
// origen de esa OT (GET /api/trabajos_ocultos ya la trae sumada, ver
// _trabajo_cadena_cantidad_producida en main.py): la OT trabada en sí casi
// nunca produjo nada -- es la cadena entera la que dice cuánto falta de
// verdad. Compartida entre el modal "Ver OT ocultas" (acá abajo) y la lista
// impresa de Cargar moldeo (index.html, _moldeoImprimirOcultas).
function _cantidadPedidoProducidaHtml(pedido, producida) {
  const ped = pedido || 0;
  const prod = producida || 0;
  const color = (ped > 0 && prod >= ped) ? 'var(--green)' : 'var(--accent)';
  return ped + ' / <span style="color:' + color + '">' + prod + '</span>';
}

function _renderPendFundirTrabadas() {
  const body = $id('pend-fundir-detalle-modal-body');
  if (!body) return;
  const imprimirBtn = $id('pend-fundir-detalle-imprimir');
  if (imprimirBtn) imprimirBtn.disabled = !_pendFundirOlvidadasRows.length && !_pendFundirOcultasRows.length;
  body.innerHTML = _pendFundirTrabadasHtml();
}

function _pendFundirTrabadasHtml(imprimir = false) {
  const olv = _pendFundirOlvidadasRows;
  const oc  = _pendFundirOcultasRows;
  const columnaAccion = imprimir ? '' : '<th></th>';

  const filasOlv = olv.length ? olv.map(r => `
    <tr${imprimir ? '' : ` class="tr-link" onclick="closePendFundirDetalleModal();_pendFundirIrATrabajo(${Number(r.ot_id)})"`}>
      <td class="pend-fundir-td-vencida"><code style="color:var(--accent)">${_pendFundirEsc(String(r.ot_id).padStart(6, '0'))}</code></td>
      <td>${_pendFundirEsc(r.nombrepieza || '—')}${r.sin_peso ? ' ' + _pendFundirEtiquetaSinPeso() : ''}</td>
      <td>${_pendFundirEsc(r.cliente_nombre || '—')}</td>
      <td style="font-size:11px;color:var(--muted)">${_pendFundirEsc(fmtFechaCorta(r.fechaprevista))}</td>
      ${imprimir ? '' : `<td style="text-align:right"><span onclick="event.stopPropagation();_pendFundirOcultarOT(${Number(r.ot_id)})" style="cursor:pointer;color:#e74c3c;font-weight:700;font-size:14px" title="Ocultar (OT trabada en Programado, corregir en Access)">&#10005;</span></td>`}
    </tr>`).join('') : `<tr><td colspan="${imprimir ? 4 : 5}" class="empty">Sin OT programadas hace más de un mes.</td></tr>`;

  const filasOc = oc.length ? oc.map(o => `
    <tr>
      <td><code${imprimir ? '' : ` style="color:var(--accent);cursor:pointer" onclick="closePendFundirDetalleModal();_pendFundirIrATrabajo(${Number(o.trabajo_id)})"`}>${_pendFundirEsc(String(o.trabajo_id).padStart(6, '0'))}</code></td>
      <td>${_pendFundirEsc(o.nombrepieza || '—')}</td>
      <td>${_pendFundirEsc(o.cliente_nombre || '—')}</td>
      <td style="text-align:right;font-weight:600;white-space:nowrap">${_cantidadPedidoProducidaHtml(o.cantidadpedida, o.cantidad_producida_cadena)}</td>
      <td style="font-size:11px;color:var(--muted)">${_pendFundirEsc(fmtFechaCorta(o.oculto_en))}</td>
      <td style="font-size:11px;color:var(--muted)">${_pendFundirEsc(o.oculto_por_nombre || (o.oculto_por_legajo != null ? 'Legajo ' + o.oculto_por_legajo : '—'))}</td>
      ${imprimir ? '' : `<td style="text-align:right"><button class="page-btn" style="font-size:11px;padding:3px 8px" onclick="_pendFundirRestaurarOT(${Number(o.trabajo_id)})" title="Volver a mostrar">&#8635; Volver a mostrar</button></td>`}
    </tr>`).join('') : `<tr><td colspan="${imprimir ? 6 : 7}" class="empty">Ninguna OT oculta.</td></tr>`;

  return `
    ${imprimir ? '' : '<div style="font-size:11px;color:var(--muted);margin-bottom:14px">Mismo mecanismo que "Ver OT ocultas" en Cargar moldeo: es un parche local para OT trabadas en Programado -- no toca Access, y ocultar/restaurar acá se ve reflejado ahí también.</div>'}
    <div style="font-weight:600;font-size:13px;margin-bottom:8px">Olvidadas &mdash; Programadas hace m&aacute;s de 1 mes, candidatas a ocultar (${olv.length})</div>
    ${_pendFundirAvisoListaSinPeso(olv)}
    <div class="tbl-wrap" style="margin-bottom:20px"><table>
      <thead><tr><th>OT</th><th>Pieza</th><th>Cliente</th><th>Prevista</th>${columnaAccion}</tr></thead>
      <tbody>${filasOlv}</tbody>
    </table></div>
    <div style="font-weight:600;font-size:13px;margin-bottom:8px">Ya ocultas (${oc.length})</div>
    <div class="tbl-wrap"><table>
      <thead><tr><th>OT</th><th>Pieza</th><th>Cliente</th><th style="text-align:right">Cant. pedido / producida</th><th>Oculta desde</th><th>Por</th>${columnaAccion}</tr></thead>
      <tbody>${filasOc}</tbody>
    </table></div>`;
}

async function _abrirPendFundirTrabadasModal() {
  const version = ++_pendFundirDetalleVersion;
  const modal = $id('pend-fundir-detalle-modal');
  const body = $id('pend-fundir-detalle-modal-body');
  const tituloEl = $id('pend-fundir-detalle-titulo');
  const imprimirBtn = $id('pend-fundir-detalle-imprimir');
  _pendFundirDetalleTitulo = 'OT ocultas';
  _pendFundirModalTipo = 'trabadas';
  _pendFundirOlvidadasRows = [];
  _pendFundirOcultasRows = [];
  if (tituloEl) tituloEl.textContent = 'OT ocultas';
  if (imprimirBtn) imprimirBtn.disabled = true;
  if (modal) modal.classList.add('open');
  if (body) body.innerHTML = '<div class="loading">Cargando...</div>';

  let olvidadas, ocultas;
  try {
    [olvidadas, ocultas] = await Promise.all([
      api('/api/dashboard/pendiente_fundir/detalle?' + _pendFundirQS({ meses: 60, olvidadas: true })),
      api('/api/trabajos_ocultos'),
    ]);
  } catch (e) {
    if (body && version === _pendFundirDetalleVersion) body.innerHTML = '<div class="empty">No se pudo cargar</div>';
    return;
  }
  if (version !== _pendFundirDetalleVersion) return;

  _pendFundirOlvidadasRows = olvidadas;
  _pendFundirOcultasRows = ocultas;
  _renderPendFundirTrabadas();
}

function _imprimirPendFundirDetalle() {
  if (_pendFundirModalTipo === 'trabadas') {
    if (_pendFundirOlvidadasRows.length || _pendFundirOcultasRows.length) {
      _imprimirPendFundirDocumento(_pendFundirDetalleTitulo, _pendFundirTrabadasHtml(true));
    }
    return;
  }
  _imprimirPendFundirFilas(_pendFundirDetalleTitulo, _pendFundirDetalleRows, { detalle: _pendFundirResumenDetalleHtml() });
}

function _imprimirPendFundirFilas(titulo, rows, { esAlerta = false, detalle = '' } = {}) {
  if (!rows.length) return;
  const mostrarColada = rows.some(r => r.fechas_colada_sugerida?.length || r.fecha_colada_sugerida);
  const totalPz = rows.reduce((s, r) => s + (r.pendientes || 0), 0);
  const totalKg = rows.reduce((s, r) => s + (r.kg_pendientes || 0), 0);
  const totalPesos = rows.reduce((s, r) => s + (r.pesos_pendientes || 0), 0);
  const cuerpo = rows.map(r => `
    <tr${_pendFundirProgramadaSinPendientes(r) ? ' class="prod-ok"' : ''}>
      <td><strong>${_pendFundirEsc(String(r.ot_id).padStart(6, '0'))}</strong></td>
      <td>${_pendFundirEsc(r.estado_label || r.estado || '—')}</td>
      <td>${_pendFundirEsc(r.nombrepieza || '—')}<div class="sub">${_pendFundirEsc(r.codigo_pieza || '')}</div></td>
      <td>${_pendFundirEsc(r.codigo_material || '—')}</td>
      <td>${_pendFundirEsc(r.cliente_nombre || '—')}<div class="sub">${_pendFundirEsc(r.codigo_cliente || '')}</div></td>
      <td class="num">${fmt(r.pendientes)}</td>
      <td class="num">${r.sin_peso ? _pendFundirEtiquetaSinPeso() : r.kg_pendientes != null ? fmtKg(r.kg_pendientes) : '—'}</td>
      ${esAlerta ? '' : `<td class="num">${r.pesos_pendientes != null ? fmtPesos(r.pesos_pendientes) : '—'}</td>`}
      <td>${_pendFundirEsc(fmtFechaCorta(r.fechaprevista))}</td>
      ${mostrarColada ? `<td>${_pendFundirFechasColadaHtml(r)}</td>` : ''}
      <td class="obs"></td>
    </tr>`).join('');
  _imprimirPendFundirDocumento(titulo, `
    ${detalle}
    <div class="resumen">${fmt(rows.length)} OT · ${fmt(totalPz)} piezas · ${fmtKg(totalKg)}${esAlerta ? '' : ' · ' + fmtPesos(totalPesos)}</div>
    ${_pendFundirAvisoListaSinPeso(rows)}
    <table><thead><tr>
      <th>OT</th><th>Estado</th><th>Pieza</th><th>Material</th><th>Cliente</th>
      <th>${rows.some(r => r.entregada) ? 'Piezas' : 'Pend.'}</th><th>Kg</th>${esAlerta ? '' : '<th>$</th>'}
      <th>Vencimiento</th>${mostrarColada ? '<th>Colada sugerida</th>' : ''}<th>Observaciones</th>
    </tr></thead><tbody>${cuerpo}</tbody></table>`);
}

function _imprimirPendFundirDocumento(titulo, contenido) {
  const tituloSeguro = _pendFundirEsc(titulo);
  const w = window.open('', '_blank', 'width=1100,height=760,scrollbars=yes');
  if (!w) { alert('Permití ventanas emergentes para imprimir.'); return; }
  w.document.open();
  w.document.write(`<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">
<title>${tituloSeguro}</title><style>
:root{--muted:#555;--accent:#222;--green:#222}
*{box-sizing:border-box}body{font-family:Arial,sans-serif;color:#111;padding:18px;font-size:10px}
h1{font-size:17px;margin:0 0 4px}.resumen{color:#555;margin-bottom:14px}
.pend-fundir-resumen-fundiciones{font-weight:700;margin-bottom:8px}
dl{display:grid;grid-template-columns:max-content auto;gap:2px 10px;margin:8px 0}dd{margin:0}
table{width:100%;border-collapse:collapse}th{background:#eee;text-align:left;font-size:9px;text-transform:uppercase}
th,td{border:1px solid #ccc;padding:5px;vertical-align:top}.num{text-align:right;white-space:nowrap}.sub{font-size:8px;color:#666;margin-top:2px}.obs{min-width:90px}
.prod-ok{background-image:repeating-linear-gradient(45deg,transparent,transparent 7px,rgba(60,200,60,.28) 7px,rgba(60,200,60,.28) 14px);print-color-adjust:exact;-webkit-print-color-adjust:exact}
.pend-fundir-alerta-sin-peso{background:#fff5cf;border-left:3px solid #d49b0a;padding:6px 8px;margin-bottom:8px;font-weight:700;print-color-adjust:exact;-webkit-print-color-adjust:exact}
.pend-fundir-aviso-sin-peso{color:#624700;font-weight:700;white-space:nowrap}
@page{size:A4 landscape;margin:10mm}
@media print{body{padding:0}thead{display:table-header-group}tr{break-inside:avoid;page-break-inside:avoid}}
</style></head><body>
<h1>${tituloSeguro}</h1>
<div class="resumen">Impreso el ${fmtFechaHora(new Date(), true)}</div>
${contenido}</body></html>`);
  w.document.close();
  setTimeout(() => w.print(), 500);
}

function closePendFundirDetalleModal() {
  _pendFundirDetalleVersion += 1;
  const modal = $id('pend-fundir-detalle-modal');
  if (modal) modal.classList.remove('open');
}

// index.html tiene go(pagina, id) para navegar a la ficha de la OT; kiosk.html
// es una pantalla de solo lectura sin router y no la define -- ahi el click
// en una fila del detalle simplemente cierra el modal, sin intentar navegar.
function _pendFundirIrATrabajo(otId) {
  if (typeof go === 'function') go('trabajo', otId);
}

// "Nice number" para el paso mayor de la regla: ~6 marcas mayores prolijas
// (1/2/5 × potencia de 10) sobre el maximo actual, con 5 subdivisiones menores
// por cada una -- asi el paso depende del total en vez de ser fijo.
function _reglaPasos(maxVal) {
  if (!maxVal || maxVal <= 0) return { major: 1, minor: 0.2, subdiv: 5 };
  const rough = maxVal / 6;
  const mag = Math.pow(10, Math.floor(Math.log10(rough)));
  const norm = rough / mag;
  const niceNorm = norm < 1.5 ? 1 : norm < 3 ? 2 : norm < 7 ? 5 : 10;
  const major = niceNorm * mag;
  const subdiv = 5;
  return { major, minor: major / subdiv, subdiv };
}

// Dibuja las marcas de la regla ENCIMA de cada barra (no solo en el fondo del
// eje, que las barras tapan) -- una linea vertical por cada paso menor dentro
// del relleno de la barra, mas oscura/gruesa en cada paso mayor.
// Path de rectangulo redondeado para recortar el tramo de Batiplane al mismo
// contorno que Chart.js usa para dibujar la barra (borderRadius) -- si no,
// cuando el tramo llega hasta la punta de la barra asoma en angulo recto.
function _pathRectRedondeado(ctx, x1, y1, x2, y2, r) {
  const rr = Math.max(0, Math.min(r, Math.abs(x2 - x1) / 2, Math.abs(y2 - y1) / 2));
  ctx.beginPath();
  if (ctx.roundRect) {
    ctx.roundRect(Math.min(x1, x2), y1, Math.abs(x2 - x1), y2 - y1, rr);
  } else {
    ctx.moveTo(x1 + rr, y1);
    ctx.arcTo(x2, y1, x2, y2, rr);
    ctx.arcTo(x2, y2, x1, y2, rr);
    ctx.arcTo(x1, y2, x1, y1, rr);
    ctx.arcTo(x1, y1, x2, y1, rr);
    ctx.closePath();
  }
}

const _reglaBarraPlugin = {
  id: 'reglaBarra',
  afterDatasetsDraw(chart, args, opts) {
    if (!opts || !opts.minor) return;
    const { minor, subdiv, etiquetas, batiplaneValores, batiplaneColores, print } = opts;
    // etiquetas[datasetIndex][i]: una barra por serie (agrupadas, no apiladas)
    // -- cada una con su propia regla y su propio total, no uno combinado.
    const datasets = chart.data.datasets;
    const xScale = chart.scales.x;
    const x0 = xScale.getPixelForValue(0);
    const ctx = chart.ctx;
    ctx.save();
    datasets.forEach((ds, dsIdx) => {
      if (!chart.isDatasetVisible(dsIdx)) return;
      const meta = chart.getDatasetMeta(dsIdx);
      if (!meta || !meta.data.length) return;
      meta.data.forEach((bar, i) => {
        const v = ds.data[i] || 0;
        if (v <= 0) return;
        const top = bar.y - bar.height / 2 + 1;
        const bottom = bar.y + bar.height / 2 - 1;
        const xEnd = bar.x;

        // Porcion de Batiplane -- se resalta en un color mas oscuro sobre la
        // punta de la barra (el resto ya quedo pintado por Chart.js), en vez
        // de excluirla: nunca esconde una OT pendiente de fundir.
        const vBat = batiplaneValores && batiplaneValores[dsIdx] && batiplaneValores[dsIdx][i];
        if (vBat > 0) {
          const xBatIni = xScale.getPixelForValue(Math.max(0, v - vBat));
          const yTop = bar.y - bar.height / 2, yBottom = bar.y + bar.height / 2;
          ctx.save();
          _pathRectRedondeado(ctx, x0, yTop, xEnd, yBottom, bar.options ? (bar.options.borderRadius || 0) : 4);
          ctx.clip();
          ctx.fillStyle = batiplaneColores[dsIdx];
          ctx.fillRect(xBatIni, yTop, xEnd - xBatIni, yBottom - yTop);
          ctx.restore();
        }

        for (let n = 1; n * minor < v; n++) {
          const tickVal = n * minor;
          const px = xScale.getPixelForValue(tickVal);
          if (px <= x0 || px >= xEnd) continue;
          const esMayor = Math.round(tickVal / minor) % subdiv === 0;
          ctx.strokeStyle = esMayor ? 'rgba(13,17,23,.55)' : 'rgba(13,17,23,.22)';
          ctx.lineWidth = esMayor ? 1.5 : 1;
          ctx.beginPath();
          ctx.moveTo(px, top);
          ctx.lineTo(px, bottom);
          ctx.stroke();
        }
        // Total al final de cada barra -- en la imagen impresa no hay tooltip
        // para ver el valor exacto al pasar el mouse, asi que queda a la vista.
        const etiqueta = etiquetas && etiquetas[dsIdx] && etiquetas[dsIdx][i];
        if (etiqueta != null) {
          ctx.fillStyle = print ? '#000' : '#c9d1d9';
          ctx.font = (print ? '700 15px' : '700 11px') + ' system-ui, -apple-system, sans-serif';
          ctx.textAlign = 'left';
          ctx.textBaseline = 'middle';
          ctx.fillText(String(etiqueta), xEnd + 6, bar.y);
        }
      });
    });
    ctx.restore();
  },
};
Chart.register(_reglaBarraPlugin);

function _ordenarPorGrupos(data) {
  const porCodigo = new Map(data.map(d => [d.codigo, d]));
  const usados = new Set();
  const ordenada = [];
  const grupos = [];
  for (const codigos of _PEND_FUNDIR_GRUPOS) {
    const startIdx = ordenada.length;
    // kg y pesos por serie -- el plugin suma solo lo que este visible segun la
    // leyenda, asi apagar "Fundido" tambien saca su parte del total de la llave.
    const tot = {
      kgInicial: 0, kgProgramado: 0, kgFundido: 0,
      kgInicialBatiplane: 0, kgProgramadoBatiplane: 0, kgFundidoBatiplane: 0,
      pesosInicial: 0, pesosProgramado: 0, pesosFundido: 0,
      pesosInicialBatiplane: 0, pesosProgramadoBatiplane: 0, pesosFundidoBatiplane: 0,
    };
    let huboAlguno = false;
    for (const cod of codigos) {
      const d = porCodigo.get(cod);
      if (!d) continue;
      ordenada.push(d);
      usados.add(cod);
      tot.kgInicial += d.inicial.kg_pendientes || 0;
      tot.kgProgramado += d.programado.kg_pendientes || 0;
      tot.kgFundido += d.fundido.kg_pendientes || 0;
      tot.kgInicialBatiplane += (d.inicial.batiplane && d.inicial.batiplane.kg_pendientes) || 0;
      tot.kgProgramadoBatiplane += (d.programado.batiplane && d.programado.batiplane.kg_pendientes) || 0;
      tot.kgFundidoBatiplane += (d.fundido.batiplane && d.fundido.batiplane.kg_pendientes) || 0;
      tot.pesosInicial += d.inicial.pesos_pendientes || 0;
      tot.pesosProgramado += d.programado.pesos_pendientes || 0;
      tot.pesosFundido += d.fundido.pesos_pendientes || 0;
      tot.pesosInicialBatiplane += (d.inicial.batiplane && d.inicial.batiplane.pesos_pendientes) || 0;
      tot.pesosProgramadoBatiplane += (d.programado.batiplane && d.programado.batiplane.pesos_pendientes) || 0;
      tot.pesosFundidoBatiplane += (d.fundido.batiplane && d.fundido.batiplane.pesos_pendientes) || 0;
      huboAlguno = true;
    }
    if (huboAlguno) grupos.push({ startIdx, endIdx: ordenada.length - 1, ...tot });
  }
  for (const d of data) { if (!usados.has(d.codigo)) ordenada.push(d); }
  return { ordenada, grupos };
}

// Llave "{" a la izquierda de las etiquetas del eje, con el kg total del
// grupo -- se dibuja en el margen izquierdo reservado via layout.padding.
function _dibujarLlave(ctx, xLabel, yTop, yBottom, prof) {
  const yMid = (yTop + yBottom) / 2;
  const xSpine = xLabel - prof;
  const xTip = xSpine - prof;
  ctx.beginPath();
  ctx.moveTo(xLabel, yTop);
  ctx.bezierCurveTo(xSpine, yTop, xSpine, yMid - prof, xTip, yMid);
  ctx.bezierCurveTo(xSpine, yMid + prof, xSpine, yBottom, xLabel, yBottom);
  ctx.stroke();
  return xTip;
}

const _grupoLlavePlugin = {
  id: 'grupoLlave',
  afterDraw(chart, args, opts) {
    if (!opts || !opts.grupos || !opts.grupos.length) return;
    const meta0 = chart.getDatasetMeta(0);
    const meta1 = chart.getDatasetMeta(1);
    const meta2 = chart.getDatasetMeta(2);
    if (!meta0 || !meta0.data.length) return;
    const ctx = chart.ctx;
    // chart.scales.y.left es el borde del margen reservado por layout.padding.left
    // -- chart.chartArea.left queda DESPUES de las etiquetas del eje (5, 1, 3...),
    // dibujar ahi las tapa en vez de quedar en el margen libre.
    const xLabel = chart.scales.y.left - 4;
    const prof = opts.print ? 10 : 8;
    // Togglear una serie en la leyenda saca su parte del kg de la llave --
    // el total mostrado siempre coincide con lo que las barras estan mostrando.
    const inicialVisible = chart.isDatasetVisible(0);
    const progVisible = chart.isDatasetVisible(1);
    const fundVisible = chart.isDatasetVisible(2);
    ctx.save();
    ctx.strokeStyle = opts.print ? '#333' : '#8b929e';
    ctx.lineWidth = 1.5;
    const fontSize = opts.print ? 11 : 9;
    ctx.font = (opts.print ? '700 ' : '700 ') + fontSize + 'px system-ui, -apple-system, sans-serif';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    const colorProg    = opts.print ? _COLOR_PROGRAMADO_PRINT : '#7cc0f8';
    const colorFund     = opts.print ? _COLOR_FUNDIDO_PRINT : '#ffc477';
    const colorInicial  = opts.print ? _COLOR_INICIAL_PRINT : '#b39ddb';
    const colorProgBat = opts.print ? _COLOR_PROGRAMADO_BATIPLANE_PRINT : _COLOR_PROGRAMADO_BATIPLANE;
    const colorFundBat  = opts.print ? _COLOR_FUNDIDO_BATIPLANE_PRINT : _COLOR_FUNDIDO_BATIPLANE;
    // La llave siempre muestra $ en modo pesos, kg en los otros dos modos --
    // es una anotacion secundaria (no la metrica principal de las barras), y
    // kg es el dato mas accionable salvo cuando el usuario pidio ver plata.
    const f = opts.modo === 'pesos' ? fmtPesos : fmtKg;
    const pfx = opts.modo === 'pesos' ? 'pesos' : 'kg';
    opts.grupos.forEach((g) => {
      const barTop = meta0.data[g.startIdx];
      const barBottomEl = (meta2 && meta2.data[g.endIdx]) || (meta1 && meta1.data[g.endIdx]) || meta0.data[g.endIdx];
      if (!barTop || !barBottomEl) return;
      const yTop = barTop.y - barTop.height / 2 - 3;
      const yBottom = barBottomEl.y + barBottomEl.height / 2 + 3;
      const xTip = _dibujarLlave(ctx, xLabel, yTop, yBottom, prof);
      // Total de Programado y de Fundido por separado, y dentro de cada uno
      // Batiplane tambien aparte (resto + Batiplane, se omite el renglon que
      // de cero) -- mismo criterio que las barras y el calendario, nunca un
      // numero mezclado.
      const yMid = (yTop + yBottom) / 2;
      const lineas = [];
      if (inicialVisible) {
        const bat = g[pfx + 'InicialBatiplane'] || 0;
        const resto = g[pfx + 'Inicial'] - bat;
        if (resto > 0) lineas.push({ texto: f(resto), color: colorInicial });
        if (bat > 0) lineas.push({ texto: f(bat), color: _COLOR_INICIAL_BATIPLANE });
      }
      if (progVisible) {
        const bat = g[pfx + 'ProgramadoBatiplane'] || 0;
        const resto = g[pfx + 'Programado'] - bat;
        if (resto > 0) lineas.push({ texto: f(resto), color: colorProg });
        if (bat > 0) lineas.push({ texto: f(bat), color: colorProgBat });
      }
      if (fundVisible) {
        const bat = g[pfx + 'FundidoBatiplane'] || 0;
        const resto = g[pfx + 'Fundido'] - bat;
        if (resto > 0) lineas.push({ texto: f(resto), color: colorFund });
        if (bat > 0) lineas.push({ texto: f(bat), color: colorFundBat });
      }
      const gap = fontSize + 2;
      const yIni = yMid - (lineas.length - 1) * gap / 2;
      lineas.forEach((linea, i) => {
        ctx.fillStyle = linea.color;
        ctx.fillText(linea.texto, xTip - 6, yIni + i * gap);
      });
    });
    ctx.restore();
  },
};
Chart.register(_grupoLlavePlugin);

// Texto de resumen (arriba del grafico): togglear "Programado"/"Fundido" en
// la leyenda saca esa serie de los totales y de su propio renglon, no solo
// de las barras -- son los mismos numeros, calculados con la misma logica.
function _pendFundirResumenTexto(chart, data, modo) {
  const inicialVisible = chart.isDatasetVisible(0);
  const progVisible = chart.isDatasetVisible(1);
  const fundVisible = chart.isDatasetVisible(2);
  const segTotal = (d, campo) =>
    (inicialVisible ? (d.inicial[campo] || 0) : 0) + (progVisible ? (d.programado[campo] || 0) : 0) + (fundVisible ? (d.fundido[campo] || 0) : 0);
  const grupoTotal = (grupo, campo) => data.reduce((s, d) => s + (d[grupo][campo] || 0), 0);
  const totalPzsSinPeso = data.reduce((s, d) => s + segTotal(d, 'piezas_sin_peso'), 0);
  const totalPzsSinPrecio = data.reduce((s, d) => s + segTotal(d, 'piezas_sin_precio'), 0);
  const totalOts = data.reduce((s, d) => s + segTotal(d, 'ots'), 0);
  const totalPzs = data.reduce((s, d) => s + segTotal(d, 'piezas_pendientes'), 0);
  const totalKg  = data.reduce((s, d) => s + segTotal(d, 'kg_pendientes'), 0);
  const totalPesos = data.reduce((s, d) => s + segTotal(d, 'pesos_pendientes'), 0);
  const sufijoMonto = modo === 'kg' ? (' · ' + fmtKg(totalKg)) : modo === 'pesos' ? (' · ' + fmtPesos(totalPesos)) : '';
  // Mismas clases/colores que los badges Inicial/Programado/Fundido del
  // calendario (.cal-badge.cal-ini/cal-prog/cal-fund en pend_fundir.css) --
  // pedido explicito del usuario para que este renglon se lea tan rapido
  // como esas tags, en vez de ser un bloque de texto plano.
  const _CLASE_RESUMEN_GRUPO = { inicial: 'cal-ini', programado: 'cal-prog', fundido: 'cal-fund' };
  const resumenGrupo = (grupo, nombre) => {
    const texto = nombre + ': ' + fmt(grupoTotal(grupo, 'ots')) + ' OT' + (grupoTotal(grupo, 'ots') !== 1 ? 's' : '')
      + ' · ' + fmt(grupoTotal(grupo, 'piezas_pendientes')) + ' piezas'
      + (modo === 'kg' ? ' · ' + fmtKg(grupoTotal(grupo, 'kg_pendientes'))
         : modo === 'pesos' ? ' · ' + fmtPesos(grupoTotal(grupo, 'pesos_pendientes')) : '');
    return `<span class="cal-badge ${_CLASE_RESUMEN_GRUPO[grupo]}">${texto}</span>`;
  };
  const partes = [];
  if (inicialVisible) partes.push(resumenGrupo('inicial', 'Inicial'));
  if (progVisible) partes.push(resumenGrupo('programado', 'Programado'));
  if (fundVisible) partes.push(resumenGrupo('fundido', 'Fundido'));
  return totalOts + ' OT' + (totalOts !== 1 ? 's' : '') + ' activas · ' + fmt(totalPzs) + ' piezas'
    + sufijoMonto
    + (modo === 'kg' && totalPzsSinPeso > 0 ? ' · ⚠ ' + fmt(totalPzsSinPeso) + ' sin peso cargado (kg incompleto)' : '')
    + (modo === 'pesos' && totalPzsSinPrecio > 0 ? ' · ⚠ ' + fmt(totalPzsSinPrecio) + ' sin precio cargado ($ incompleto)' : '')
    + (partes.length ? ' — ' + partes.join(' · ') : '');
}

// afterUpdate (no solo al crear el grafico) para que un toggle de leyenda
// -- que dispara su propio chart.update() interno -- deje el texto sincronizado
// sin que cada call site tenga que acordarse de llamarlo a mano.
const _pendFundirSubtituloPlugin = {
  id: 'pendFundirSubtitulo',
  afterUpdate(chart, args, opts) {
    if (!opts || !opts.subtitleId) return;
    const sub = $id(opts.subtitleId);
    if (sub) sub.innerHTML = _pendFundirResumenTexto(chart, opts.data, opts.modo);
  },
};
Chart.register(_pendFundirSubtituloPlugin);

// Config compartida entre el grafico interactivo (tema oscuro, en pantalla) y
// el que se genera aparte para imprimir (fondo blanco, letra mas grande) --
// print:true cambia colores/tamaños, nunca la logica de los pasos de la regla.
// modo: 'piezas' | 'kg' | 'pesos'.
function _pendFundirChartConfig(data, modo, print, subtitleId) {
  const { ordenada, grupos } = _ordenarPorGrupos(data);
  data = ordenada;
  const campoValor = { piezas: 'ots', kg: 'kg_pendientes', pesos: 'pesos_pendientes' }[modo];
  const valorSegmento = (seg) => seg[campoValor] || 0;
  const etiquetaSegmento = (v) => modo === 'kg' ? fmtKg(v) : modo === 'pesos' ? fmtPesos(v) : fmt(v) + ' OT' + (v !== 1 ? 's' : '');
  const inicialVals = data.map(d => valorSegmento(d.inicial));
  const progVals = data.map(d => valorSegmento(d.programado));
  const fundVals = data.map(d => valorSegmento(d.fundido));
  // Batiplane, mismo valor/metrica que la barra entera (kg u OTs segun el
  // modo) -- se resalta con otro color en la punta de la barra, nunca se resta.
  const inicialBatVals = data.map(d => valorSegmento(d.inicial.batiplane || {}));
  const progBatVals = data.map(d => valorSegmento(d.programado.batiplane || {}));
  const fundBatVals = data.map(d => valorSegmento(d.fundido.batiplane || {}));
  // Barras agrupadas (lado a lado), no apiladas -- cada una con su propio
  // total, asi que el paso de la regla sale del maximo de CUALQUIER barra
  // individual, no de la suma de las dos.
  const etiquetas = [inicialVals.map(etiquetaSegmento), progVals.map(etiquetaSegmento), fundVals.map(etiquetaSegmento)];
  const { major, minor, subdiv } = _reglaPasos(Math.max(...inicialVals, ...progVals, ...fundVals, 0));
  const esMayor = (val) => Math.round(val / minor) % subdiv === 0;

  const opts = chartDefaults();
  opts.indexAxis = 'y';
  opts.plugins.legend.display = true;
  opts.plugins.legend.labels = { color: print ? '#000' : '#8b929e', font: { size: print ? 13 : 11 } };
  opts.layout = { padding: {
    right: print ? 76 : 56, // lugar para el numero total al final de cada barra
    left: grupos.length ? (print ? 110 : 90) : 0, // lugar para la llave + kg del grupo
  } };
  opts.plugins.reglaBarra = {
    minor, subdiv, etiquetas, print,
    batiplaneValores: [inicialBatVals, progBatVals, fundBatVals],
    batiplaneColores: [
      print ? _COLOR_INICIAL_BATIPLANE_PRINT : _COLOR_INICIAL_BATIPLANE,
      print ? _COLOR_PROGRAMADO_BATIPLANE_PRINT : _COLOR_PROGRAMADO_BATIPLANE,
      print ? _COLOR_FUNDIDO_BATIPLANE_PRINT : _COLOR_FUNDIDO_BATIPLANE,
    ],
  };
  opts.plugins.grupoLlave = { grupos, print, modo };
  // Solo en pantalla -- la imagen de impresion es una captura estatica sin
  // leyenda clickeable, no tiene sentido sincronizar un texto que no cambia.
  if (!print && subtitleId) opts.plugins.pendFundirSubtitulo = { data, modo, subtitleId };
  if (print) { opts.animation = false; opts.responsive = false; }
  // Clic en una barra -- Programado o Fundido de un material -- abre la
  // lista de OTs detras de ese numero. No tiene sentido en la imagen impresa.
  if (!print) {
    opts.onHover = (evt, elements) => { evt.native.target.style.cursor = elements.length ? 'pointer' : 'default'; };
    opts.onClick = (evt, elements) => {
      if (!elements || !elements.length) return;
      const { datasetIndex, index } = elements[0];
      const d = data[index];
      const estados = ['I', 'P', 'F'];
      const nombres = ['Inicial', 'Programado', 'Fundido'];
      const campos = ['inicial', 'programado', 'fundido'];
      const estado = estados[datasetIndex];
      const nombre = nombres[datasetIndex];
      const seg = d[campos[datasetIndex]];
      if (!seg || !seg.ots) return;
      _abrirPendFundirDetalle(`${nombre} — Material ${d.material} (${d.codigo})`, { codigo: d.codigo, estado });
    };
  }
  // Eje tipo regla: paso mayor "prolijo" (1/2/5×10^n) segun el maximo actual, con
  // 5 subdivisiones menores mas finas y sin etiqueta -- las marcas mayores, mas
  // oscuras y con el numero, son las que se leen de un vistazo.
  // Chart.js llama font/color en una fase interna de medicion de ancho del eje
  // (_maxDigits) donde ctx.tick todavia no existe -- sin el chequeo esto tira
  // undefined.value y rompe el build entero, dejando el canvas vacio.
  opts.scales.x = {
    min: 0,
    ticks: {
      stepSize: minor,
      color: (ctx) => (ctx.tick && esMayor(ctx.tick.value)) ? (print ? '#000' : '#c9d1d9') : (print ? '#666' : '#484f58'),
      font: (ctx) => (ctx.tick && esMayor(ctx.tick.value)) ? { size: print ? 13 : 11, weight: '700' } : { size: print ? 11 : 9 },
      callback: (val) => esMayor(val) ? fmt(Math.round(val)) : '',
    },
    grid: {
      color: (ctx) => (ctx.tick && esMayor(ctx.tick.value)) ? (print ? '#999' : '#3d4450') : (print ? '#ddd' : '#21262d'),
      lineWidth: (ctx) => (ctx.tick && esMayor(ctx.tick.value)) ? 1.5 : 1,
    },
  };
  if (print) {
    opts.scales.y = { ticks: { color: '#000', font: { size: 14, weight: '700' } }, grid: { color: '#eee' } };
  }
  opts.plugins.tooltip = { callbacks: {
    title: (items) => data[items[0].dataIndex].material,
    label: (ctx) => {
      const campos = ['inicial', 'programado', 'fundido'];
      const nombres = ['Inicial', 'Programado', 'Fundido'];
      const seg = data[ctx.dataIndex][campos[ctx.datasetIndex]];
      const nombre = nombres[ctx.datasetIndex];
      if (modo === 'piezas') {
        return nombre + ': ' + fmt(seg.ots) + ' OT' + (seg.ots !== 1 ? 's' : '') + ' · ' + fmt(seg.piezas_pendientes) + ' piezas';
      }
      const f = modo === 'kg' ? fmtKg : fmtPesos;
      return nombre + ': ' + fmt(seg.piezas_pendientes) + ' piezas · ' + f(seg[campoValor]);
    },
    afterLabel: (ctx) => {
      const seg = data[ctx.dataIndex][['inicial', 'programado', 'fundido'][ctx.datasetIndex]];
      const lineas = [];
      const bat = seg.batiplane;
      if (bat && bat.ots) {
        const f = modo === 'kg' ? fmtKg : modo === 'pesos' ? fmtPesos : null;
        lineas.push('◆ De los cuales, Batiplane: ' + fmt(bat.ots) + ' OT' + (bat.ots !== 1 ? 's' : '')
          + (f ? ' · ' + f(bat[campoValor]) : ' · ' + fmt(bat.piezas_pendientes) + ' piezas'));
      }
      if (modo === 'kg' && seg.piezas_sin_peso) {
        lineas.push(seg.piezas_sin_peso >= seg.piezas_pendientes
          ? '⚠ Sin ninguna pieza con peso cargado — kg desconocido'
          : '⚠ ' + fmt(seg.piezas_sin_peso) + ' de ' + fmt(seg.piezas_pendientes) + ' piezas sin peso cargado — kg incompleto');
      }
      if (modo === 'pesos' && seg.piezas_sin_precio) {
        lineas.push(seg.piezas_sin_precio >= seg.piezas_pendientes
          ? '⚠ Sin ninguna pieza con precio cargado — $ desconocido'
          : '⚠ ' + fmt(seg.piezas_sin_precio) + ' de ' + fmt(seg.piezas_pendientes) + ' piezas sin precio cargado — $ incompleto');
      }
      return lineas.length ? lineas : undefined;
    }
  } };

  const sinPesoTotal = (d) => (d.inicial.piezas_sin_peso || 0) + (d.programado.piezas_sin_peso || 0) + (d.fundido.piezas_sin_peso || 0);
  const sinPrecioTotal = (d) => (d.inicial.piezas_sin_precio || 0) + (d.programado.piezas_sin_precio || 0) + (d.fundido.piezas_sin_precio || 0);
  const faltaDato = (d) => (modo === 'kg' && sinPesoTotal(d) > 0) || (modo === 'pesos' && sinPrecioTotal(d) > 0);
  const colorInicial    = print ? _COLOR_INICIAL_PRINT : _COLOR_INICIAL;
  const colorProgramado = print ? _COLOR_PROGRAMADO_PRINT : _COLOR_PROGRAMADO;
  const colorFundido    = print ? _COLOR_FUNDIDO_PRINT : _COLOR_FUNDIDO;

  return {
    type: 'bar',
    data: {
      labels: data.map(d => d.codigo + (faltaDato(d) ? ' ⚠' : '')),
      datasets: [
        { label: 'Inicial',    data: inicialVals, backgroundColor: colorInicial,    borderRadius: 4 },
        { label: 'Programado', data: progVals, backgroundColor: colorProgramado, borderRadius: 4 },
        { label: 'Fundido',    data: fundVals, backgroundColor: colorFundido,    borderRadius: 4 },
      ],
    },
    options: opts,
  };
}

function _drawPendienteFundirChart(canvasId, subtitleId, data) {
  const canvas = $id(canvasId);
  if (!canvas) return;
  if (!data.length) {
    canvas.closest('.chart-box').innerHTML = '<div class="empty">Sin piezas pendientes de fundir</div>';
    return;
  }
  const modo = _pendFundirModo;
  const kgBtn = $id('pend-fundir-kg-btn');
  if (kgBtn) kgBtn.textContent = { piezas: 'Ver en kg', kg: 'Ver en $', pesos: 'Ver en piezas' }[modo];

  // .chart-box trae una altura fija (240px) pensada para los demas graficos
  // de la app -- ahi, con Programado y Fundido lado a lado por cada material,
  // las barras quedaban cada vez mas finas cuanto mas materiales hay pendientes.
  // Alto proporcional a la cantidad de filas para que el grosor de barra no
  // dependa de cuantos materiales entren, con un piso igual al de siempre.
  const chartBox = canvas.closest('.chart-box');
  if (chartBox) chartBox.style.height = Math.max(240, data.length * 46 + 60) + 'px';

  if (_pendFundirCharts[canvasId]) { _pendFundirCharts[canvasId].destroy(); _pendFundirCharts[canvasId] = null; }
  _pendFundirCharts[canvasId] = new Chart(canvas, _pendFundirChartConfig(data, modo, false, subtitleId));
}


function _imprimirPendienteFundir() {
  const ids = _pendFundirIds;
  const data = _pendFundirData;
  if (!ids || !data || !data.length) { alert('Esperá a que termine de cargar el gráfico.'); return; }
  const sub = ids.subtitleId ? $id(ids.subtitleId) : null;
  const subtitle = sub ? sub.textContent : '';
  const now = fmtFechaHora(new Date(), true);

  // Grafico aparte para imprimir (fondo blanco, letra mas grande) en vez del
  // canvas de pantalla -- ese usa colores pensados para el tema oscuro de la
  // app y quedarian invisibles sobre una hoja blanca.
  const printCanvas = document.createElement('canvas');
  printCanvas.width = 1600;
  printCanvas.height = 800;
  const printChart = new Chart(printCanvas, _pendFundirChartConfig(data, _pendFundirModo, true));
  const imgData = printCanvas.toDataURL('image/png');
  printChart.destroy();

  const w = window.open('', '_blank', 'width=900,height=700,scrollbars=yes');
  if (!w) { alert('Permitir ventanas emergentes para usar esta función.'); return; }
  w.document.open();
  w.document.write(`<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8">
<title>Pendiente de fundir por material</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:system-ui,-apple-system,sans-serif;color:#111;background:#fff;padding:24px 28px}
h1{font-size:17px;font-weight:700;color:#333;margin-bottom:3px}
.period{font-size:11px;color:#888;margin-bottom:16px}
.print-date{font-size:16px;color:#000;font-weight:700}
img{width:100%;display:block;background:#fff;border:1px solid #ddd;border-radius:6px;padding:12px}
@media print{body{padding:0}@page{margin:15mm;size:A4 landscape}}
</style></head><body>
<h1>Pendiente de fundir por material</h1>
<div class="period"><span class="print-date">Impreso: ${now}</span>${subtitle ? ' &middot; ' + subtitle : ''}</div>
<div style="display:flex;align-items:center;gap:6px;font-size:10px;color:#888;margin-bottom:10px">
  <span style="width:9px;height:9px;border-radius:2px;background:${_COLOR_PROGRAMADO_BATIPLANE_PRINT};display:inline-block;flex-shrink:0"></span>
  <span style="width:9px;height:9px;border-radius:2px;background:${_COLOR_FUNDIDO_BATIPLANE_PRINT};display:inline-block;flex-shrink:0"></span>
  <span>Batiplane (color más oscuro, dentro de cada barra)</span>
</div>
<img src="${imgData}" alt="Pendiente de fundir por material">
</body></html>`);
  w.document.close();
  setTimeout(() => w.print(), 500);
}
