// THPermissions' load hook (harness/shims/THPermissions.swift): Swift has no initializer that runs when a library
// loads, so this C constructor calls the shim's entry point. Linked into the same library by harness/permissions.py.

extern void th_permissions_init(void);

__attribute__((constructor)) static void THPermissionsLoad(void) {
    th_permissions_init();
}
