/**
 * Commute View - Client-side logic for commute recommendations
 * 
 * Handles:
 * - Loading commute data from /api/commute
 * - Rendering route cards with metrics
 * - Drawing the commute map with Leaflet from /api/maps/commute
 * - Card/map interaction (click to highlight and zoom)
 */

(function() {
    'use strict';
    
    let commuteData = null;
    let activeCard = null;
    let commuteMap = null;
    // Route polylines by card direction ('to-work' / 'to-home').
    const routeLines = {};

    // The API's direction keys use underscores; the cards use hyphens.
    const CARD_DIRECTION = { to_work: 'to-work', to_home: 'to-home' };
    
    /**
     * Initialize the commute view
     */
    function init() {
        console.log('Initializing commute view...');
        loadCommuteData();
    }
    
    /**
     * Load commute data from API
     */
    async function loadCommuteData() {
        const cardsContainer = document.getElementById('commute-cards');
        
        try {
            const response = await fetch('/api/commute');
            const data = await response.json();
            
            if (data.status === 'success') {
                commuteData = data;
                renderCommuteCards(data);
                loadCommuteMap();
            } else {
                if (cardsContainer) showError(cardsContainer, data.message || 'Failed to load commute data');
            }
        } catch (error) {
            console.error('Error loading commute data:', error);
            if (cardsContainer) showError(cardsContainer, 'Unable to load commute recommendations');
        }
    }
    
    /**
     * Render commute route cards
     */
    function renderCommuteCards(data) {
        const cardsContainer = document.getElementById('commute-cards');
        if (!cardsContainer) return;
        cardsContainer.innerHTML = '';
        
        // Render To Work card
        if (data.to_work && data.to_work.status === 'success') {
            const toWorkCard = createCommuteCard(data.to_work, 'to-work', '🚴 To Work');
            cardsContainer.appendChild(toWorkCard);
        }
        
        // Render To Home card
        if (data.to_home && data.to_home.status === 'success') {
            const toHomeCard = createCommuteCard(data.to_home, 'to-home', '🏠 To Home');
            cardsContainer.appendChild(toHomeCard);
        }
        
        // If no routes available
        if (cardsContainer.children.length === 0) {
            showError(cardsContainer, 'No commute routes available');
        }
    }
    
    /**
     * Create a commute card element
     */
    function createCommuteCard(recommendation, direction, label) {
        const card = document.createElement('div');
        card.className = `commute-card ${direction}`;
        card.setAttribute('data-direction', direction);
        card.setAttribute('role', 'button');
        card.setAttribute('tabindex', '0');
        card.setAttribute('aria-label', `${label} route recommendation`);
        
        const route = recommendation.route;
        const score = recommendation.score;
        const scorePercent = typeof score === 'number' ? (score <= 1 ? score * 100 : score) : 0;
        const scoreClass = scorePercent >= 70 ? '' : scorePercent >= 50 ? 'medium' : 'low';
        
        // Format metrics — API returns distance in km, duration in minutes, elevation in meters
        const durationMin = Math.round(route.duration);
        const distance = window.formatDistance ? window.formatDistance(route.distance) : `${route.distance.toFixed(1)} km`;
        const elevation = window.formatElevation ? window.formatElevation(route.elevation) : `${Math.round(route.elevation)} m`;
        
        // Weather data
        const weather = recommendation.weather || {};
        const temp = weather.temperature ? `${Math.round(weather.temperature)}°F` : 'N/A';
        const wind = weather.wind_speed ? `${Math.round(weather.wind_speed)} mph` : 'N/A';
        const precip = weather.precipitation !== undefined ? `${Math.round(weather.precipitation)}%` : 'N/A';
        const severity = window.getWeatherSeverity(weather); // Issue #112
        
        // Time window
        const timeWindow = recommendation.time_window || 'Today';
        const isToday = recommendation.is_today !== false;
        
        card.innerHTML = `
            <div class="commute-card-header">
                <div class="commute-direction">${label}</div>
                <div class="commute-score ${scoreClass}">${Math.round(scorePercent)}</div>
            </div>
            <div class="commute-route-name">${escapeHtml(route.name)}</div>
            <div class="commute-time-window">
                <i class="bi bi-clock"></i> ${escapeHtml(timeWindow)}
                ${isToday ? '<span class="badge bg-primary ms-2">Today</span>' : '<span class="badge bg-secondary ms-2">Tomorrow</span>'}
            </div>
            <div class="mb-2">
                <span class="badge bg-${severity.color} commute-weather-badge" title="Weather conditions: ${severity.label}">
                    ${severity.icon} ${severity.label}
                </span>
            </div>
            <div class="commute-metrics">
                <div class="commute-metric">
                    <i class="bi bi-clock-fill"></i>
                    <span>${durationMin} min</span>
                </div>
                <div class="commute-metric">
                    <i class="bi bi-signpost-fill"></i>
                    <span>${distance}</span>
                </div>
                <div class="commute-metric">
                    <i class="bi bi-thermometer-half"></i>
                    <span>${temp}</span>
                </div>
                <div class="commute-metric">
                    <i class="bi bi-wind"></i>
                    <span>${wind}</span>
                </div>
                <div class="commute-metric">
                    <i class="bi bi-droplet-fill"></i>
                    <span>${precip}</span>
                </div>
                <div class="commute-metric">
                    <i class="bi bi-graph-up"></i>
                    <span>${elevation}</span>
                </div>
            </div>
        `;
        
        // Add click handler
        card.addEventListener('click', () => handleCardClick(card, direction));
        card.addEventListener('keypress', (e) => {
            if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                handleCardClick(card, direction);
            }
        });
        
        return card;
    }
    
    /**
     * Handle card click - highlight card and zoom map
     */
    function handleCardClick(card, direction) {
        // Remove active class from all cards
        document.querySelectorAll('.commute-card').forEach(c => {
            c.classList.remove('active');
        });
        
        // Add active class to clicked card
        card.classList.add('active');
        activeCard = direction;
        
        // Highlight the selected route's polyline in the map
        highlightRouteOnMap(direction);
        
        // Scroll to card on mobile
        if (window.innerWidth < 768) {
            card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }
    }
    
    /**
     * Emphasise the selected direction's route and subdue the other one
     */
    function highlightRouteOnMap(direction) {
        Object.entries(routeLines).forEach(([lineDirection, line]) => {
            const selected = lineDirection === direction;
            line.setStyle({ opacity: selected ? 1 : 0.3, weight: selected ? 8 : 5 });
            if (selected) line.bringToFront();
        });
    }

    /**
     * Home/Work pin: a round marker in the brand colors (CSS .commute-map-pin)
     */
    function pinIcon(kind) {
        const icon = kind === 'work' ? 'bi-briefcase-fill' : 'bi-house-fill';
        return L.divIcon({
            className: `commute-map-pin commute-map-pin-${kind === 'work' ? 'work' : 'home'}`,
            html: `<i class="bi ${icon}" aria-hidden="true"></i>`,
            iconSize: [32, 32],
            iconAnchor: [16, 16],
            popupAnchor: [0, -16],
        });
    }

    /**
     * Draw the commute map from /api/maps/commute. popup_html and tooltip
     * come HTML-escaped from the server (app/services/commute_service.py).
     */
    function renderCommuteMap(data) {
        const container = document.getElementById('commute-map-container');
        if (!container) return;
        if (commuteMap) {
            commuteMap.remove();
            Object.keys(routeLines).forEach(key => delete routeLines[key]);
        }

        commuteMap = L.map(container).setView(data.center, data.zoom || 13);
        L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
            attribution: '© OpenStreetMap contributors',
            maxZoom: 19
        }).addTo(commuteMap);

        const bounds = L.latLngBounds([]);
        (data.routes || []).forEach(route => {
            const line = L.polyline(route.coordinates, {
                color: route.color,
                weight: route.weight || 7,
                opacity: route.opacity || 0.85,
            }).addTo(commuteMap);
            line.bindPopup(route.popup_html, { maxWidth: 320 });
            line.bindTooltip(route.tooltip, { sticky: true, className: 'route-tooltip' });
            bounds.extend(line.getBounds());

            const direction = CARD_DIRECTION[route.direction];
            if (direction) {
                routeLines[direction] = line;
                // Clicking a route selects its card, like clicking the card
                line.on('click', () => {
                    const card = document.querySelector(`.commute-card.${direction}`);
                    if (card) handleCardClick(card, direction);
                    else highlightRouteOnMap(direction);
                });
            }
        });

        (data.markers || []).forEach(marker => {
            L.marker(marker.position, { icon: pinIcon(marker.kind), title: marker.tooltip })
                .addTo(commuteMap)
                .bindPopup(marker.popup_html, { maxWidth: 320 })
                .bindTooltip(marker.tooltip);
            bounds.extend(marker.position);
        });

        if (bounds.isValid()) {
            commuteMap.fitBounds(bounds, { padding: [30, 30] });
        }
        if (activeCard) highlightRouteOnMap(activeCard);
        // Layout may not be final at init (card heights settle after render)
        setTimeout(() => commuteMap && commuteMap.invalidateSize(), 100);
    }

    /**
     * Load commute map data
     */
    async function loadCommuteMap() {
        const container = document.getElementById('commute-map-container');
        if (!container) return;
        if (typeof L === 'undefined') {
            showMapError(container, 'Map library failed to load');
            return;
        }

        try {
            const response = await fetch('/api/maps/commute');
            const data = await response.json();
            if (response.ok && data.status === 'success') {
                renderCommuteMap(data);
            } else {
                showMapError(container, data.message || 'Failed to load map');
            }
        } catch (error) {
            console.error('Error loading commute map:', error);
            showMapError(container, 'Unable to load map');
        }
    }

    /**
     * Show error message in cards container
     */
    function showError(container, message) {
        container.innerHTML = `
            <div class="alert alert-warning" role="alert">
                <div class="d-flex align-items-center mb-2">
                    <i class="bi bi-exclamation-triangle me-2"></i>
                    <strong>Commute Unavailable</strong>
                </div>
                <p class="mb-2 small">${escapeHtml(message)}</p>
                <button type="button" class="btn btn-sm btn-outline-primary commute-error-retry-btn">
                    <i class="bi bi-arrow-clockwise"></i> Retry
                </button>
            </div>
        `;
        container.querySelector('.commute-error-retry-btn').addEventListener('click', () => location.reload());
    }
    
    /**
     * Show error message in map container
     */
    function showMapError(container, message) {
        if (commuteMap) {
            commuteMap.remove();
            commuteMap = null;
        }
        container.innerHTML = `
            <div class="commute-map-error" role="status">
                <i class="bi bi-exclamation-triangle" aria-hidden="true"></i>
                <h3>Map Unavailable</h3>
                <p>${escapeHtml(message)}</p>
            </div>
        `;
    }

    // Initialize on DOM ready
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
