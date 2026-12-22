// Only the entry button is loaded globally. Feature failures stay inside the staff UI.
window.StaffUI = Object.freeze({
    button() {
        return '<button type="button" class="btn btn-secondary btn-sm" data-staff onclick="StaffUI.open()">' +
            (state.user.role==='trainer' ? smsText('Personal y cuentas','培训绑号') :
                smsText('Personal y números de empleado','员工档案与工号')) + '</button>';
    },
    async open() {
        const viewer = state.user;
        try {
            const directory = await import('./staff/directory.js');
            if (viewer === state.user) directory.openStaff();
        } catch {
            showToast(smsText('Personal no disponible','员工档案暂时不可用'),'error');
        }
    }
});
