// Native saves report their own location or share prompt. Only the browser
// needs a generic download notification from the calling page.
export async function downloadBlob(blob, name) {
    const mobile = window.MobileNative;
    if (mobile?.isApp()) {
        await mobile.saveFile(blob, name);
        return { native: true };
    }
    const link = document.createElement('a');
    link.href = URL.createObjectURL(blob);
    link.download = name;
    document.body.appendChild(link);
    try {
        link.click();
    } finally {
        link.remove();
        URL.revokeObjectURL(link.href);
    }
    return { native: false };
}

// Preserve server filenames (including _INCOMPLETO_) for both CSV and XLSX.
export async function downloadCsvExport(url, fallbackName, notify) {
    const response = await fetch(url, { credentials: 'include' });
    if (!response.ok) {
        const data = await response.json().catch(() => null);
        throw new Error(data?.error || 'Error al exportar');
    }
    const toast = notify || window.showToast;
    const headers = response.headers;
    const until = headers.get('X-Archive-Until');
    if (until) toast('仅导出已同步部分，截止 ' + until + '（VE，不含该秒）', 'warning');

    const disposition = headers.get('Content-Disposition') || '';
    const match = /(?:^|;)\s*filename\s*=\s*(?:"([^"]*)"|([^;]+))/i.exec(disposition);
    const fileName = match?.[1] || match?.[2]?.trim() || fallbackName;
    const { native } = await downloadBlob(await response.blob(), fileName);
    if (headers.get('X-Export-Truncated') === '1') {
        const total = headers.get('X-Provider-Total') || '-';
        const got = headers.get('X-Exported-Rows') || '-';
        toast('Datos INCOMPLETOS (' + got + '/' + total + '). Reduzca el rango de fechas.', 'error');
    } else if (!native) {
        toast('Exportacion completada', 'success');
    }
}
