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
