/**
 * North POS - IndexedDB Client Engine & Offline Sync Manager
 * Incluye gestión del catálogo, tickets, turnos y promociones (Capítulo 7)
 */
class PosDB {
    constructor() {
        this.dbName = 'NorthPOS_DB';
        this.dbVersion = 3; // Incrementado a v3 para SPEC-016 v2.0 (devoluciones, bonos_locales, supervisores_cache)
        this.db = null;
    }

    /**
     * Copia "plana" (JSON puro) de cualquier dato antes de escribirlo en IndexedDB.
     * Los Proxies reactivos de Alpine.js no son clonables por el algoritmo de IndexedDB
     * y provocan DataCloneError en .put()/.add().
     */
    static toPlain(data) {
        if (data === undefined || data === null) return data;
        try {
            return JSON.parse(JSON.stringify(data));
        } catch (e) {
            console.warn('[PosDB] toPlain: JSON falló, se intenta structuredClone:', e);
            try {
                return structuredClone(data);
            } catch (e2) {
                console.error('[PosDB] toPlain: no fue posible clonar el dato.', e2);
                return data;
            }
        }
    }

    async init() {
        return new Promise((resolve, reject) => {
            const request = indexedDB.open(this.dbName, this.dbVersion);

            request.onupgradeneeded = (event) => {
                const db = event.target.result;

                // Catalog Store
                if (!db.objectStoreNames.contains('catalog')) {
                    const catalogStore = db.createObjectStore('catalog', { keyPath: 'id_articulo' });
                    catalogStore.createIndex('referencia', 'referencia', { unique: false });
                    catalogStore.createIndex('codigo_barras', 'codigo_barras', { unique: false });
                    catalogStore.createIndex('nom_articulo', 'nom_articulo', { unique: false });
                }

                // Terceros Store
                if (!db.objectStoreNames.contains('terceros')) {
                    const tercerosStore = db.createObjectStore('terceros', { keyPath: 'id_tercero' });
                    tercerosStore.createIndex('nom_tercero', 'nom_tercero', { unique: false });
                }

                // Tickets Store
                if (!db.objectStoreNames.contains('tickets')) {
                    const ticketStore = db.createObjectStore('tickets', { keyPath: 'ticket_id' });
                    ticketStore.createIndex('sync_status', 'sync_status', { unique: false });
                    ticketStore.createIndex('fch_timestamp', 'fch_timestamp', { unique: false });
                }

                // Shift Info Store
                if (!db.objectStoreNames.contains('shift')) {
                    db.createObjectStore('shift', { keyPath: 'key' });
                }

                // Promociones Store (Capítulo 7)
                if (!db.objectStoreNames.contains('promociones')) {
                    db.createObjectStore('promociones', { keyPath: 'id_promocion' });
                }

                // Devoluciones Store (SPEC-016 v2.0)
                if (!db.objectStoreNames.contains('devoluciones')) {
                    const devStore = db.createObjectStore('devoluciones', { keyPath: 'devolucion_id' });
                    devStore.createIndex('sync_status', 'sync_status', { unique: false });
                    devStore.createIndex('turno_id', 'turno_id', { unique: false });
                }

                // Bonos Locales Store (SPEC-016 v2.0)
                if (!db.objectStoreNames.contains('bonos_locales')) {
                    const bonosStore = db.createObjectStore('bonos_locales', { keyPath: 'codigo_bono' });
                    bonosStore.createIndex('estado', 'estado', { unique: false });
                }

                // Caché Offline de Supervisores (SPEC-016 v2.0)
                if (!db.objectStoreNames.contains('supervisores_cache')) {
                    db.createObjectStore('supervisores_cache', { keyPath: 'cache_key' });
                }
            };

            request.onsuccess = (event) => {
                this.db = event.target.result;
                console.log('[PosDB] IndexedDB inicializada correctamente (v3).');
                this.runGarbageCollection();
                resolve(this.db);
            };

            request.onerror = (event) => {
                console.error('[PosDB] Error al abrir IndexedDB:', event.target.error);
                reject(event.target.error);
            };
        });
    }

    // --- CATÁLOGO ---
    async saveCatalog(items) {
        if (!this.db) await this.init();
        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('catalog', 'readwrite');
            const store = tx.objectStore('catalog');
            store.clear();

            const plainItems = PosDB.toPlain(items) || [];
            plainItems.forEach(item => {
                store.put(item);
            });

            tx.oncomplete = () => {
                console.log(`[PosDB] Catálogo cargado en IndexedDB (${plainItems.length} artículos).`);
                resolve(true);
            };
            tx.onerror = (e) => reject(e.target.error);
        });
    }

    async getCatalog() {
        if (!this.db) await this.init();
        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('catalog', 'readonly');
            const store = tx.objectStore('catalog');
            const req = store.getAll();
            req.onsuccess = () => resolve(req.result || []);
            req.onerror = (e) => reject(e.target.error);
        });
    }

    /**
     * Búsqueda offline de artículo para Devolución Sin Tiquete (SPEC-016 v2.0).
     * Retorna siempre un único artículo terminado (es_compuesto: false, componentes: []),
     * sin desglosar sub-componentes aunque en el catálogo sea una ancheta/kit.
     */
    async buscarArticuloOffline(codigo) {
        if (!this.db) await this.init();
        const qRaw = String(codigo || '').trim();
        if (!qRaw) return null;
        const qUp = qRaw.toUpperCase();

        const allCatalog = await this.getCatalog();
        if (!Array.isArray(allCatalog) || allCatalog.length === 0) return null;

        // Prioridad: coincidencia exacta por id_articulo, codigo_barras, referencia/cod_articulo, luego parcial por nombre
        let found = allCatalog.find(it =>
            String(it.id_articulo || '').trim().toUpperCase() === qUp ||
            String(it.codigo_barras || '').trim().toUpperCase() === qUp ||
            String(it.referencia || '').trim().toUpperCase() === qUp ||
            String(it.cod_articulo || '').trim().toUpperCase() === qUp
        );
        if (!found) {
            found = allCatalog.find(it =>
                String(it.nom_articulo || it.descripcion || '').trim().toUpperCase().includes(qUp)
            );
        }
        if (!found) return null;

        let precioConImp = Number(found.precio || 0);
        // Si es un producto compuesto/ancheta con precio 0 en cabecera, sumar el precio de sus componentes en un único escalar
        if (precioConImp <= 0 && found.es_compuesto && Array.isArray(found.componentes) && found.componentes.length > 0) {
            const mapById = {};
            allCatalog.forEach(a => {
                mapById[String(a.id_articulo || '').trim()] = a;
            });
            let sumaComp = 0;
            found.componentes.forEach(comp => {
                const subArt = mapById[String(comp.id_articulo || '').trim()];
                const cant = Number(comp.cantidad) > 0 ? Number(comp.cantidad) : 1;
                if (subArt) {
                    sumaComp += cant * Number(subArt.precio || 0);
                }
            });
            if (sumaComp > 0) {
                precioConImp = Math.round(sumaComp * 100) / 100;
            }
        }

        const pIva = Number(found.porc_gravamen != null ? found.porc_gravamen : (found.porcentaje_iva || 0));
        const incFijo = Number(found.vlr_inc_fijo_unit != null ? found.vlr_inc_fijo_unit : (found.vlr_impoconsumo_unitario || 0));
        const saldo = Math.max(0, precioConImp - incFijo);
        const baseNeta = Math.round((saldo / (1 + (pIva / 100))) * 100) / 100;
        const vlrIva = Math.round((precioConImp - incFijo - baseNeta) * 100) / 100;

        return {
            id_articulo: String(found.id_articulo || '').trim(),
            cod_articulo: String(found.referencia || found.cod_articulo || found.id_articulo || '').trim(),
            referencia: String(found.referencia || found.cod_articulo || found.id_articulo || '').trim(),
            codigo_barras: String(found.codigo_barras || '').trim(),
            descripcion: String(found.nom_articulo || found.descripcion || '').trim(),
            nom_articulo: String(found.nom_articulo || found.descripcion || '').trim(),
            unidad_medida: String(found.unidad_medida || 'UND').trim(),
            precio: precioConImp,
            porc_gravamen: pIva,
            porcentaje_iva: pIva,
            vlr_inc_fijo_unit: incFijo,
            precio_unitario_neto: baseNeta,
            vlr_iva_unitario: vlrIva,
            vlr_impoconsumo_unitario: incFijo,
            precio_unitario_con_impuestos: precioConImp,
            precio_lista_con_impuestos: precioConImp,
            es_compuesto: false,
            componentes: [],
        };
    }

    // --- TERCEROS / CLIENTES (CACHÉ OFFLINE) ---
    async saveTerceros(tercerosList, tokenEmpresa = '') {
        if (!this.db) await this.init();
        const items = PosDB.toPlain(tercerosList) || [];
        if (!Array.isArray(items) || items.length === 0) return true;
        const tok = String(tokenEmpresa || '').trim();

        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('terceros', 'readwrite');
            const store = tx.objectStore('terceros');
            items.forEach(raw => {
                if (!raw || !raw.id_tercero) return;
                const idT = String(raw.id_tercero).trim();
                const codT = String(raw.cod_tercero || raw.nit || raw.num_documento || idT).trim();
                const nomT = String(raw.nom_tercero || raw.nombre_cliente || raw.nombre || '').trim();
                store.put({
                    ...raw,
                    id_tercero: idT,
                    cod_tercero: codT,
                    nit: codT,
                    nom_tercero: nomT,
                    nombre_cliente: nomT,
                    token_empresa: String(raw.token_empresa || tok).trim(),
                });
            });
            tx.oncomplete = () => resolve(true);
            tx.onerror = (e) => reject(e.target.error);
        });
    }

    async getTerceros(tokenEmpresa = '') {
        if (!this.db) await this.init();
        const tok = String(tokenEmpresa || '').trim();
        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('terceros', 'readonly');
            const req = tx.objectStore('terceros').getAll();
            req.onsuccess = () => {
                const all = req.result || [];
                if (!tok) {
                    resolve(all);
                    return;
                }
                resolve(all.filter(t => !t.token_empresa || String(t.token_empresa).trim() === tok));
            };
            req.onerror = (e) => reject(e.target.error);
        });
    }

    // --- PROMOCIONES (CAPÍTULO 7) ---
    async savePromociones(promos) {
        if (!this.db) await this.init();
        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('promociones', 'readwrite');
            const store = tx.objectStore('promociones');
            store.clear();

            const plainPromos = PosDB.toPlain(promos) || [];
            plainPromos.forEach(p => {
                store.put(p);
            });

            tx.oncomplete = () => {
                console.log(`[PosDB] ${plainPromos.length} Reglas de promociones guardadas en IndexedDB.`);
                resolve(true);
            };
            tx.onerror = (e) => reject(e.target.error);
        });
    }

    async getPromociones() {
        if (!this.db) await this.init();
        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('promociones', 'readonly');
            const store = tx.objectStore('promociones');
            const req = store.getAll();
            req.onsuccess = () => resolve(req.result || []);
            req.onerror = (e) => reject(e.target.error);
        });
    }

    // --- TICKETS OFFLINE ---
    async saveTicket(ticket) {
        if (!this.db) await this.init();
        ticket.sync_status = false;
        ticket.fch_timestamp = Date.now();
        const plainTicket = PosDB.toPlain(ticket);

        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('tickets', 'readwrite');
            const store = tx.objectStore('tickets');
            store.put(plainTicket);

            tx.oncomplete = () => {
                console.log(`[PosDB] Ticket ${ticket.ticket_id} guardado localmente (sync_status=false).`);
                resolve(ticket);
            };
            tx.onerror = (e) => reject(e.target.error);
        });
    }

    async getUnsyncedTickets() {
        if (!this.db) await this.init();
        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('tickets', 'readonly');
            const store = tx.objectStore('tickets');
            const req = store.getAll();
            req.onsuccess = () => {
                const all = req.result || [];
                const unsynced = all.filter(t => t.sync_status === false);
                resolve(unsynced);
            };
            req.onerror = (e) => reject(e.target.error);
        });
    }

    async markTicketsSynced(ticketIds) {
        if (!this.db) await this.init();
        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('tickets', 'readwrite');
            const store = tx.objectStore('tickets');

            ticketIds.forEach(id => {
                const req = store.get(id);
                req.onsuccess = () => {
                    if (req.result) {
                        const updated = req.result;
                        updated.sync_status = true;
                        store.put(updated);
                    }
                };
            });

            tx.oncomplete = () => resolve(true);
            tx.onerror = (e) => reject(e.target.error);
        });
    }

    async getTicketByNumero(numeroTicket, tokenEmpresa = '') {
        if (!this.db) await this.init();
        const buscado = String(numeroTicket || '').trim().toUpperCase();
        if (!buscado) return null;
        const tok = String(tokenEmpresa || '').trim();
        const terceros = await this.getTerceros(tok);
        const mapTerceros = {};
        (terceros || []).forEach(ter => {
            const idT = String(ter.id_tercero || '').trim();
            if (idT) mapTerceros[idT] = ter;
        });

        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('tickets', 'readonly');
            const store = tx.objectStore('tickets');
            const req = store.getAll();
            req.onsuccess = () => {
                const all = req.result || [];
                const found = all.find(t => {
                    if (tok && t.token_empresa && String(t.token_empresa).trim() !== tok) return false;
                    const tid = String(t.ticket_id || '').trim().toUpperCase();
                    const num = String(t.numero_ticket || '').trim().toUpperCase();
                    const sinPrefijo = tid.replace(/^[0-9A-F]{8}~/i, '');
                    return tid === buscado || num === buscado || sinPrefijo === buscado;
                });
                if (!found) {
                    resolve(null);
                    return;
                }
                const idT = String(found.id_tercero || '').trim();
                const terInfo = mapTerceros[idT] || {};
                const codT = String(found.cod_tercero || found.nit_cliente || found.nit || terInfo.cod_tercero || terInfo.nit || idT).trim();
                const nomT = String(found.nom_tercero || found.nombre_cliente || terInfo.nom_tercero || terInfo.nombre_cliente || '').trim();
                resolve({
                    ...found,
                    cod_tercero: codT,
                    nit: codT,
                    nom_tercero: nomT,
                    nombre_cliente: nomT,
                });
            };
            req.onerror = (e) => reject(e.target.error);
        });
    }

    async getTicketsByCliente(nitCliente, tokenEmpresa = '') {
        if (!this.db) await this.init();
        const qRaw = String(nitCliente || '').trim();
        if (!qRaw) return [];
        const qUp = qRaw.toUpperCase();
        const qNorm = qUp.replace(/[\s\-\.]/g, '');
        const qSinDv = qUp.split('-')[0].replace(/\D/g, '');
        const tok = String(tokenEmpresa || '').trim();

        // 1. Consultar store 'terceros' (filtrado por token_empresa) por nit/cod_tercero/num_documento o nombre parcial
        const terceros = await this.getTerceros(tok);
        const idsTercerosCoincidentes = new Set();
        const mapTercerosPorId = {};

        (terceros || []).forEach(ter => {
            const idT = String(ter.id_tercero || '').trim();
            const idUp = idT.toUpperCase();
            const codT = String(ter.cod_tercero || ter.nit || ter.num_documento || '').trim();
            const codUp = codT.toUpperCase();
            const codNorm = codUp.replace(/[\s\-\.]/g, '');
            const codSinDv = codUp.split('-')[0].replace(/\D/g, '');
            const nomT = String(ter.nom_tercero || ter.nombre_cliente || ter.nombre || '').trim();
            const nomUp = nomT.toUpperCase();

            if (idT) {
                mapTercerosPorId[idUp] = {
                    id_tercero: idT,
                    cod_tercero: codT || idT,
                    nit: codT || idT,
                    nom_tercero: nomT,
                    nombre_cliente: nomT,
                };
            }

            const coincideCod = (
                idUp === qUp ||
                codUp === qUp ||
                (qNorm && codNorm === qNorm) ||
                (qSinDv && qSinDv.length >= 5 && codSinDv === qSinDv) ||
                (codUp && codUp.includes(qUp))
            );
            const coincideNom = nomUp && nomUp.includes(qUp);

            if (coincideCod || coincideNom) {
                if (idUp) idsTercerosCoincidentes.add(idUp);
                if (codUp) idsTercerosCoincidentes.add(codUp);
                if (codNorm) idsTercerosCoincidentes.add(codNorm);
            }
        });

        // 2. Filtrar store 'tickets' por id_tercero en idsTercerosCoincidentes o coincidencia directa en campos del tiquete
        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('tickets', 'readonly');
            const store = tx.objectStore('tickets');
            const req = store.getAll();
            req.onsuccess = () => {
                const all = req.result || [];
                const matches = all.filter(t => {
                    if (tok && t.token_empresa && String(t.token_empresa).trim() !== tok) return false;
                    const idT = String(t.id_tercero || '').trim().toUpperCase();
                    const idNorm = idT.replace(/[\s\-\.]/g, '');
                    const codT = String(t.cod_tercero || t.nit_cliente || t.nit || '').trim().toUpperCase();
                    const codNorm = codT.replace(/[\s\-\.]/g, '');
                    const nomT = String(t.nom_tercero || t.nombre_cliente || '').trim().toUpperCase();

                    if (idsTercerosCoincidentes.has(idT) || (idNorm && idsTercerosCoincidentes.has(idNorm))) {
                        return true;
                    }
                    if (codT && (idsTercerosCoincidentes.has(codT) || (codNorm && idsTercerosCoincidentes.has(codNorm)))) {
                        return true;
                    }
                    return (
                        idT === qUp ||
                        codT === qUp ||
                        (qNorm && (idNorm === qNorm || codNorm === qNorm)) ||
                        idT.includes(qUp) ||
                        (codT && codT.includes(qUp)) ||
                        (nomT && nomT.includes(qUp))
                    );
                }).map(t => {
                    const idT = String(t.id_tercero || '').trim();
                    const terInfo = mapTercerosPorId[idT.toUpperCase()] || {};
                    const codFinal = String(t.cod_tercero || t.nit_cliente || t.nit || terInfo.cod_tercero || idT).trim();
                    const nomFinal = String(t.nom_tercero || t.nombre_cliente || terInfo.nom_tercero || '').trim();
                    return {
                        ...t,
                        cod_tercero: codFinal,
                        nit: codFinal,
                        nom_tercero: nomFinal,
                        nombre_cliente: nomFinal,
                    };
                });

                matches.sort((a, b) => Number(b.fch_timestamp || 0) - Number(a.fch_timestamp || 0));
                resolve(matches);
            };
            req.onerror = (e) => reject(e.target.error);
        });
    }

    async buscarTicketsPorClienteOffline(criterio, tokenEmpresa = '') {
        return this.getTicketsByCliente(criterio, tokenEmpresa);
    }

    // --- DEVOLUCIONES OFFLINE (SPEC-016 v2.0) ---
    async saveDevolucion(devolucionObj) {
        if (!this.db) await this.init();
        const plain = PosDB.toPlain(devolucionObj) || {};
        if (!plain.devolucion_id) {
            plain.devolucion_id = String(plain.numero_devolucion || ('DEV-' + Date.now())).trim();
        }
        plain.sync_status = plain.sync_status || 'PENDING';
        plain.fch_timestamp = plain.fch_timestamp || Date.now();

        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('devoluciones', 'readwrite');
            const store = tx.objectStore('devoluciones');
            store.put(plain);
            tx.oncomplete = () => {
                console.log(`[PosDB] Devolución ${plain.devolucion_id} guardada localmente (sync_status=${plain.sync_status}).`);
                resolve(plain);
            };
            tx.onerror = (e) => reject(e.target.error);
        });
    }

    async getUnsyncedDevoluciones() {
        if (!this.db) await this.init();
        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('devoluciones', 'readonly');
            const store = tx.objectStore('devoluciones');
            if (store.indexNames.contains('sync_status')) {
                const idx = store.index('sync_status');
                const req = idx.getAll('PENDING');
                req.onsuccess = () => resolve(req.result || []);
                req.onerror = (e) => reject(e.target.error);
            } else {
                const req = store.getAll();
                req.onsuccess = () => {
                    const all = req.result || [];
                    resolve(all.filter(d => d.sync_status === 'PENDING' || d.sync_status === false));
                };
                req.onerror = (e) => reject(e.target.error);
            }
        });
    }

    async markDevolucionesSynced(devolucionIds) {
        if (!this.db) await this.init();
        const ids = Array.isArray(devolucionIds) ? devolucionIds : [];
        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('devoluciones', 'readwrite');
            const store = tx.objectStore('devoluciones');
            const nowTs = Date.now();

            ids.forEach(id => {
                const req = store.get(id);
                req.onsuccess = () => {
                    if (req.result) {
                        const updated = req.result;
                        updated.sync_status = 'SYNCED';
                        updated.synced_at = nowTs;
                        store.put(updated);
                    }
                };
            });

            tx.oncomplete = () => resolve(true);
            tx.onerror = (e) => reject(e.target.error);
        });
    }

    async getDevolucionesByTurno(turnoId) {
        if (!this.db) await this.init();
        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('devoluciones', 'readonly');
            const store = tx.objectStore('devoluciones');
            const req = store.getAll();
            req.onsuccess = () => {
                const all = req.result || [];
                if (turnoId === undefined || turnoId === null || turnoId === '') {
                    resolve(all);
                    return;
                }
                const tidStr = String(turnoId);
                resolve(all.filter(d => String(d.turno_id ?? '') === tidStr));
            };
            req.onerror = (e) => reject(e.target.error);
        });
    }

    // --- BONOS LOCALES (SPEC-016 v2.0) ---
    async saveBonoLocal(bonoObj) {
        if (!this.db) await this.init();
        const plain = PosDB.toPlain(bonoObj) || {};
        plain.codigo_bono = String(plain.codigo_bono || '').trim().toUpperCase();
        if (!plain.codigo_bono) {
            return Promise.reject(new Error('codigo_bono es obligatorio para saveBonoLocal.'));
        }
        plain.estado = String(plain.estado || 'ACTIVO').trim().toUpperCase();
        plain.updated_at = Date.now();

        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('bonos_locales', 'readwrite');
            tx.objectStore('bonos_locales').put(plain);
            tx.oncomplete = () => resolve(plain);
            tx.onerror = (e) => reject(e.target.error);
        });
    }

    async getBonoLocal(codigoBono) {
        if (!this.db) await this.init();
        const codigo = String(codigoBono || '').trim().toUpperCase();
        if (!codigo) return null;
        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('bonos_locales', 'readonly');
            const req = tx.objectStore('bonos_locales').get(codigo);
            req.onsuccess = () => resolve(req.result || null);
            req.onerror = (e) => reject(e.target.error);
        });
    }

    async descontarSaldoBonoLocal(codigoBono, montoRedimido) {
        if (!this.db) await this.init();
        const codigo = String(codigoBono || '').trim().toUpperCase();
        const monto = Number(montoRedimido || 0);
        if (!codigo || !(monto > 0)) return null;

        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('bonos_locales', 'readwrite');
            const store = tx.objectStore('bonos_locales');
            const req = store.get(codigo);
            let resultado = null;

            req.onsuccess = () => {
                if (req.result) {
                    const bono = req.result;
                    const actual = Number(bono.saldo_disponible || 0);
                    const nuevoSaldo = Math.max(0, Math.round((actual - monto) * 100) / 100);
                    bono.saldo_disponible = nuevoSaldo;
                    bono.estado = nuevoSaldo <= 0 ? 'AGOTADO' : 'REDIMIDO_PARCIAL';
                    bono.updated_at = Date.now();
                    store.put(bono);
                    resultado = bono;
                }
            };

            tx.oncomplete = () => resolve(resultado);
            tx.onerror = (e) => reject(e.target.error);
        });
    }

    // --- CACHÉ OFFLINE DE SUPERVISORES (SPEC-016 v2.0) ---
    async saveSupervisorCache(tokenEmpresa, username, rol, offlineHash) {
        if (!this.db) await this.init();
        const tok = String(tokenEmpresa || '').trim();
        const usr = String(username || '').toLowerCase().trim();
        const rolUp = String(rol || '').toUpperCase().trim();
        const hash = String(offlineHash || '').trim().toLowerCase();
        if (!usr || !hash) return null;

        const record = {
            cache_key: `${tok}:${usr}`,
            token_empresa: tok,
            supervisor_username: String(username || '').trim(),
            rol: rolUp,
            offline_hash: hash,
            updated_at: Date.now(),
        };

        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('supervisores_cache', 'readwrite');
            tx.objectStore('supervisores_cache').put(record);
            tx.oncomplete = () => resolve(record);
            tx.onerror = (e) => reject(e.target.error);
        });
    }

    async validarSupervisorOffline(tokenEmpresa, username, pin) {
        if (!this.db) await this.init();
        const tok = String(tokenEmpresa || '').trim();
        const usr = String(username || '').toLowerCase().trim();
        const rawPin = String(pin ?? '');
        if (!usr || !rawPin) {
            return { ok: false, message: 'Debe ingresar usuario y clave/PIN de supervisor.' };
        }
        if (typeof crypto === 'undefined' || !crypto.subtle) {
            return { ok: false, message: 'Web Crypto API no disponible en este navegador para validación offline.' };
        }

        const cacheKey = `${tok}:${usr}`;
        const cached = await new Promise((resolve, reject) => {
            const tx = this.db.transaction('supervisores_cache', 'readonly');
            const req = tx.objectStore('supervisores_cache').get(cacheKey);
            req.onsuccess = () => resolve(req.result || null);
            req.onerror = (e) => reject(e.target.error);
        });

        if (!cached || !cached.offline_hash) {
            return { ok: false, message: 'Supervisor no registrado en caché offline de esta caja.' };
        }

        const rolUp = String(cached.rol || '').toUpperCase().trim();
        if (rolUp !== 'SUPERVISOR' && rolUp !== 'DBA') {
            return { ok: false, message: 'Permiso denegado: solo roles SUPERVISOR o DBA autorizan devoluciones.' };
        }

        const payload = `${tok}:${usr}:${rawPin}`;
        const msgBuffer = new TextEncoder().encode(payload);
        const hashBuffer = await crypto.subtle.digest('SHA-256', msgBuffer);
        const hashHex = Array.from(new Uint8Array(hashBuffer))
            .map(b => b.toString(16).padStart(2, '0'))
            .join('');

        if (hashHex !== String(cached.offline_hash).toLowerCase()) {
            return { ok: false, message: 'Clave o PIN de supervisor incorrecto (validación offline).' };
        }

        return {
            ok: true,
            supervisor_username: cached.supervisor_username || usr,
            rol: rolUp,
            offline_hash: hashHex,
        };
    }

    // --- TURNO ACTIVO (offline) ---
    // Store 'shift': keyPath = 'key'. El turno vigente se guarda siempre con key = 'active_shift'.
    async saveShift(shiftData) {
        if (!this.db) await this.init();
        const record = { ...PosDB.toPlain(shiftData || {}), key: 'active_shift', updated_at: Date.now() };
        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('shift', 'readwrite');
            tx.objectStore('shift').put(record);
            tx.oncomplete = () => resolve(record);
            tx.onerror = (e) => reject(e.target.error);
            tx.onabort = (e) => reject(e.target.error);
        });
    }

    async getShift() {
        if (!this.db) await this.init();
        return new Promise((resolve, reject) => {
            const tx = this.db.transaction('shift', 'readonly');
            const req = tx.objectStore('shift').get('active_shift');
            req.onsuccess = () => resolve(req.result || null);
            req.onerror = (e) => reject(e.target.error);
        });
    }

    // --- GARBAGE COLLECTION (PURGA LOCAL 3 DÍAS) ---
    async runGarbageCollection() {
        if (!this.db) return;
        const THREE_DAYS_MS = 3 * 24 * 60 * 60 * 1000;
        const now = Date.now();
        const cutoff = now - THREE_DAYS_MS;

        const tx = this.db.transaction('tickets', 'readwrite');
        const store = tx.objectStore('tickets');
        const req = store.getAll();

        req.onsuccess = () => {
            const tickets = req.result || [];
            let purgedCount = 0;
            tickets.forEach(ticket => {
                if (ticket.sync_status === true && ticket.fch_timestamp < cutoff) {
                    store.delete(ticket.ticket_id);
                    purgedCount++;
                }
            });
            if (purgedCount > 0) {
                console.log(`[PosDB] Garbage Collection ejecutado: ${purgedCount} tickets antiguos purgados.`);
            }
        };
    }
}

window.posDB = new PosDB();
