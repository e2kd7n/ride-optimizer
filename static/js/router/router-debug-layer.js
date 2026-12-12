/**
 * router-debug-layer.js — own router (#645, #646): draws a routing area's
 * graph package over the Explore map. Dev/debug only: explore.js loads this
 * file (and graph-format.js) only when the page URL has ?router_debug=<area>,
 * e.g. /explore.html?router_debug=chicago-north. The package is the one the
 * server serves for that routing area (/api/router/areas, uploaded by
 * tools/router/publish.js); without one, a local build that
 * `node tools/router/build_graph.js` wrote to static/router-debug/<area>/.
 *
 * Layers (toggle in the layer control, top right):
 *   Ride edges     — solid blue; busy roads thicker
 *   Walk edges     — dashed orange; click one for its OSM way and length
 *   Roadless z14 / z17 — grey shading: tiles no usable edge crosses
 *   Graph area     — the package's bbox
 * Edges and z17 tiles are drawn for the current view only, from zoom 13 in.
 */
(function (root) {
    'use strict';

    const MIN_EDGE_ZOOM = 13;
    const COLORS = { ride: '#1f6feb', walk: '#e8590c', roadless: '#5c636a', area: '#212529' };

    /** Where the package is: the one the server serves for this routing area
     *  (#646), else a local build in static/router-debug/<area>/. */
    async function locate(area) {
        try {
            const r = await fetch('/api/router/areas');
            if (r.ok) {
                const a = (await r.json()).areas.find(x => x.id === area && x.package);
                if (a) return { source: 'server', manifest: a.package.manifest, bin: a.package.url, ways: a.package.ways_url };
            }
        } catch (err) { /* no router API: fall back to a local build */ }
        const base = `/router-debug/${encodeURIComponent(area)}/`;
        const r = await fetch(base + 'manifest.json');
        if (!r.ok) throw new Error(`no package for ${area} on the server or in static/router-debug/ (HTTP ${r.status})`);
        return { source: 'local', manifest: await r.json(), bin: base + 'graph.bin', ways: base + 'ways.bin' };
    }

    async function attach(map, area) {
        const RG = root.RouterGraph;
        const t0 = performance.now();
        const loc = await locate(area);
        const manifest = loc.manifest;
        const [buf, ways] = await Promise.all([
            fetch(loc.bin).then(r => { if (!r.ok) throw new Error(`graph.bin HTTP ${r.status}`); return r.arrayBuffer(); }),
            // The way-id sidecar only feeds the walk-edge popups: optional.
            loc.ways ? fetch(loc.ways).then(r => (r.ok ? r.arrayBuffer() : null), () => null) : null,
        ]);
        const tFetched = performance.now();
        const g = RG.decodeGraph(buf, manifest);
        if (ways) { try { g.attachWays(ways); } catch (err) { console.warn('[router debug]', err.message); } }
        if (manifest.attribution && map.attributionControl) map.attributionControl.addAttribution(`Router graph: ${manifest.attribution}`);
        const index14 = g.buildTileIndex(14);
        const roadless = { 14: g.roadlessRuns(14), 17: g.roadlessRuns(17) };
        const tReady = performance.now();
        console.info(`[router debug] ${area} (${loc.source}, format v${manifest.version}, OSM ${manifest.osmTimestamp}): ${g.nodeCount} nodes, ${g.edgeCount} edges, ` +
            `${(buf.byteLength / 1048576).toFixed(2)} MiB; fetch ${(tFetched - t0).toFixed(0)} ms, ` +
            `decode+index+roadless ${(tReady - tFetched).toFixed(0)} ms`);

        const renderer = L.canvas({ padding: 0.3 });
        const ride = L.layerGroup().addTo(map);
        const walk = L.layerGroup().addTo(map);
        const r14 = L.layerGroup().addTo(map);
        const r17 = L.layerGroup();
        const bbox = manifest.bbox;
        const areaRect = L.rectangle([[bbox[0], bbox[1]], [bbox[2], bbox[3]]], {
            color: COLORS.area, weight: 1, dashArray: '6 4', fill: false, interactive: false,
        }).addTo(map);

        // z14 roadless: few enough to draw once.
        for (const [y, x0, x1] of roadless[14]) r14.addLayer(runRect(RG, 14, y, x0, x1, renderer));

        L.control.layers(null, {
            'Router: ride edges': ride, 'Router: walk edges': walk,
            'Router: roadless z14': r14, 'Router: roadless z17': r17, 'Router: graph area': areaRect,
        }, { collapsed: false }).addTo(map);

        const status = L.control({ position: 'bottomleft' });
        status.onAdd = () => {
            const div = L.DomUtil.create('div', 'router-debug-status');
            div.style.cssText = 'background:#fff;padding:4px 8px;font:12px/1.4 monospace;border-radius:4px';
            return div;
        };
        status.addTo(map);

        function redraw() {
            ride.clearLayers(); walk.clearLayers(); r17.clearLayers();
            const z = map.getZoom();
            const b = map.getBounds().pad(0.2);
            const view = [b.getSouth(), b.getWest(), b.getNorth(), b.getEast()];
            if (z < MIN_EDGE_ZOOM) {
                status.getContainer().textContent = `router ${area}: ${g.edgeCount} edges — zoom in to ${MIN_EDGE_ZOOM}+ to draw them`;
                return;
            }
            const rideLines = [], busyLines = [];
            let nWalk = 0;
            for (const e of g.edgesInBox(view, index14)) {
                const geom = g.edgeGeometry(e);
                if (g.mode(e) === RG.MODE_RIDE) {
                    (g.edgeFlags[e] & RG.EDGE_BUSY ? busyLines : rideLines).push(geom);
                } else {
                    nWalk++;
                    const line = L.polyline(geom, { renderer, color: COLORS.walk, weight: 4, dashArray: '6 5', opacity: 0.95 });
                    line.bindPopup(() => walkPopup(g, e));
                    walk.addLayer(line);
                }
            }
            if (rideLines.length) ride.addLayer(L.polyline(rideLines, { renderer, color: COLORS.ride, weight: 2, opacity: 0.8, interactive: false }));
            if (busyLines.length) ride.addLayer(L.polyline(busyLines, { renderer, color: COLORS.ride, weight: 4, opacity: 0.8, interactive: false }));
            const t = RG.tileGrid(view, 17);
            for (const [y, x0, x1] of roadless[17]) {
                if (y < t.y0 || y >= t.y0 + t.h || x1 < t.x0 || x0 >= t.x0 + t.w) continue;
                r17.addLayer(runRect(RG, 17, y, x0, x1, renderer));
            }
            status.getContainer().textContent = `router ${area}: ${rideLines.length + busyLines.length} ride + ${nWalk} walk edges in view`;
        }
        map.on('moveend zoomend', redraw);
        redraw();
        if (!map.getBounds().intersects(areaRect.getBounds())) map.fitBounds(areaRect.getBounds());
        return { graph: g, manifest };
    }

    /** One shaded rectangle for a run of roadless tiles [x0..x1] on row y. */
    function runRect(RG, zoom, y, x0, x1, renderer) {
        const a = RG.tileBounds(x0, y, zoom), b = RG.tileBounds(x1, y, zoom);
        return L.rectangle([[a[0], a[1]], [b[2], b[3]]], {
            renderer, stroke: false, fillColor: COLORS.roadless, fillOpacity: zoom === 14 ? 0.25 : 0.35, interactive: false,
        });
    }

    function walkPopup(g, e) {
        const div = document.createElement('div');
        if (!g.edgeWay) {
            div.textContent = `Walk · ${Math.round(g.edgeLen[e])} m · ${g.edgeClass(e)} (no way-id sidecar)`;
            return div;
        }
        const way = g.edgeWay[e];
        const link = document.createElement('a');
        link.href = `https://www.openstreetmap.org/way/${way}`;
        link.target = '_blank';
        link.rel = 'noopener';
        link.textContent = `way/${way}`;
        div.append('Walk · ', link, ` · ${Math.round(g.edgeLen[e])} m · ${g.edgeClass(e)}`);
        return div;
    }

    root.RouterDebugLayer = { attach };
})(typeof self !== 'undefined' ? self : this);
