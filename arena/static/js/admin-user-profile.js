//  NOCA -- Next Online Contest Administrator
//  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
//  This program is distributed in the hope that it will be useful,
//  but WITHOUT ANY WARRANTY; without even the implied warranty of
//  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

(function () {
    'use strict';

    // Sync selected role → change-role modal before it opens
    const changeRoleModal = document.getElementById('confirmChangeRoleModal');
    if (changeRoleModal) {
        const roleSelect = document.getElementById('admin-role-select');
        const hiddenRole = document.getElementById('role-modal-new-role');
        const roleNameSpan = document.getElementById('role-modal-role-name');

        changeRoleModal.addEventListener('show.bs.modal', function () {
            if (!roleSelect) return;
            const opt = roleSelect.options[roleSelect.selectedIndex];
            if (hiddenRole) hiddenRole.value = opt.value;
            if (roleNameSpan) roleNameSpan.textContent = opt.text;
        });
    }

    // Clear password inputs whenever any confirm modal closes
    const confirmModals = [
        'confirmToggleActiveModal',
        'confirmForcePwChangeModal',
        'confirmChangeRoleModal',
        'confirmToggleCanEditModal',
        'confirmDisable2FAProfileModal',
        'confirmUnlockModal',
        'confirmDeleteAccountModal',
    ];
    confirmModals.forEach(function (id) {
        const modal = document.getElementById(id);
        if (!modal) return;
        modal.addEventListener('hidden.bs.modal', function () {
            modal.querySelectorAll('input[type="password"]').forEach(function (input) {
                input.value = '';
            });
        });
        // Bootstrap focuses the dialog itself, which leaves the one field these
        // modals actually ask for a Tab away. Put the caret in it instead.
        modal.addEventListener('shown.bs.modal', function () {
            const password = modal.querySelector('input[type="password"]');
            if (password) password.focus();
        });
    });

    const deleteForm = document.querySelector('[data-account-delete-form]');
    if (deleteForm) {
        deleteForm.addEventListener('submit', function () {
            const submit = deleteForm.querySelector('button[type="submit"]');
            if (submit) {
                submit.disabled = true;
                submit.textContent = 'Deleting…';
            }
        });
    }
})();
