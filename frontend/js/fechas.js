function fmtFechaCorta(valor, vacio = '—') {
  if (valor instanceof Date) {
    if (Number.isNaN(valor.getTime())) return vacio;
    const dia = String(valor.getDate()).padStart(2, '0');
    const mes = String(valor.getMonth() + 1).padStart(2, '0');
    const anio = String(valor.getFullYear()).padStart(4, '0');
    return `${dia}/${mes}/${anio}`;
  }
  const texto = String(valor ?? '').trim();
  const iso = /^(\d{4})-(\d{2})-(\d{2})(?:$|[T ])/.exec(texto);
  if (iso) return `${iso[3]}/${iso[2]}/${iso[1]}`;
  const local = /^(\d{1,2})\/(\d{1,2})\/(\d{4})(?:$|[T ])/.exec(texto);
  if (local) return `${local[1].padStart(2, '0')}/${local[2].padStart(2, '0')}/${local[3]}`;
  return texto || vacio;
}

function fmtFechaHora(valor, segundos = false) {
  const fecha = fmtFechaCorta(valor, '');
  if (!fecha) return '';
  if (valor instanceof Date) {
    const hora = valor.toLocaleTimeString('es-AR', {
      hour: '2-digit', minute: '2-digit', ...(segundos ? { second: '2-digit' } : {}), hourCycle: 'h23',
    });
    return `${fecha} ${hora}`;
  }
  const hora = /[T ](\d{2}:\d{2})(:\d{2})?/.exec(String(valor));
  return hora ? `${fecha} ${hora[1]}${segundos ? hora[2] || '' : ''}` : fecha;
}
