"""
Maps API - Provides page-level map data for dashboard, commute, planner, and route-detail pages.
This is separate from map_api.py which provides route-specific data.

Returns map data with center, zoom, routes, markers, and layers for /api/maps/<page_type>.
"""

import html

from flask import Blueprint, current_app, has_app_context, request, jsonify
from typing import List, Dict
from src.secure_logger import SecureLogger
from app.schemas import MapQuerySchema, validate_request_args
from src.json_storage import JSONStorage

logger = SecureLogger(__name__)

bp = Blueprint('maps_api', __name__, url_prefix='/api/maps')

_storage = JSONStorage()


def load_route_groups() -> Dict:
    """Load route groups from data/route_groups.json (the data actually kept current by AnalysisService).

    Uses the shared parsed-JSON cache — this file is ~12MB and was being
    re-parsed on every /api/maps/* request (#461). The returned groups are
    shared; treat them as read-only.
    """
    if has_app_context() and getattr(current_app, 'container', None) is not None:
        return {'groups': current_app.container.repository.route_group_dicts()}
    data = _storage.read_cached('route_groups.json', default={}) or {}
    return {'groups': data.get('route_groups', [])}


# Last-resort centre when neither the home location nor map.default_center is
# configured: the geographic centre of the contiguous US (no personal data).
_FALLBACK_CENTER = [39.8283, -98.5795]


def get_default_center() -> List[float]:
    """Default map centre: the configured home location (HOME_LATITUDE /
    HOME_LONGITUDE), else ``visualization.map.default_center`` in config.yaml,
    else a neutral fallback."""
    try:
        from src.config_manager import ConfigManager
        config = ConfigManager.get_instance()
        lat = config.get('location.home.latitude')
        lon = config.get('location.home.longitude')
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
            return [float(lat), float(lon)]
        center = config.get('visualization.map.default_center')
        if isinstance(center, (list, tuple)) and len(center) == 2:
            return [float(center[0]), float(center[1])]
    except Exception as e:  # config unavailable (tests, CLI) - fall through
        logger.debug("Default map centre lookup failed: %s", e)
    return list(_FALLBACK_CENTER)


def _safe_name(source: Dict, default: str) -> str:
    """HTML-escape a route/group display name before it's embedded in
    popup_html/tooltip strings, which Leaflet renders as raw HTML client-side
    (bindPopup/bindTooltip) — group names trace back to
    Strava activity titles, which are attacker-controlled free text."""
    return html.escape(str(source.get('name') or default))


@bp.route('/<page_type>')
@validate_request_args(MapQuerySchema)
def get_map_data(page_type: str):
    """
    Get map data for a specific page type.
    
    Page types:
    - dashboard: Overview map with all route groups
    - commute: Commute routes with current recommendation
    - planner: Route planning interface
    - route-detail: Single route detail view
    
    Query params:
    - route_id: For route-detail page
    - route_type: Filter by route type (commute, long_ride, etc.)
    
    Returns:
    {
        "status": "success",
        "center": [lat, lng],
        "zoom": 12,
        "routes": [...],  # Simple routes (no layers)
        "markers": [...],  # Simple markers (no layers)
        "layers": [...]   # Feature layers with routes/markers
    }
    """
    try:
        if page_type == 'dashboard':
            return jsonify(get_dashboard_map_data())
        elif page_type == 'commute':
            return jsonify(get_commute_map_data())
        elif page_type == 'planner':
            return jsonify(get_planner_map_data())
        elif page_type == 'route-detail':
            route_id = request.args.get('route_id')
            if not route_id:
                return jsonify({'error': 'route_id required for route-detail'}), 400
            return jsonify(get_route_detail_map_data(route_id))
        else:
            return jsonify({'error': f'Unknown page type: {page_type}'}), 400
            
    except Exception as e:
        logger.error(f"Error generating map data for {page_type}: {e}", exc_info=True)
        return jsonify({
            'status': 'error',
            'message': 'Failed to load map data'
        }), 500


def get_dashboard_map_data() -> Dict:
    """
    Generate map data for dashboard page.
    Shows all route groups with layer control.
    """
    route_groups_data = load_route_groups()
    groups = route_groups_data.get('groups', [])
    
    if not groups:
        return {
            'status': 'success',
            'center': get_default_center(),
            'zoom': 12,
            'routes': [],
            'markers': [],
            'layers': []
        }
    
    # Calculate center from all routes
    all_coords = []
    for group in groups[:10]:  # Limit to first 10 groups for performance
        rep_route = group.get('representative_route', {})
        coords = rep_route.get('coordinates', [])
        if coords:
            all_coords.extend(coords)
    
    if all_coords:
        center_lat = sum(c[0] for c in all_coords) / len(all_coords)
        center_lng = sum(c[1] for c in all_coords) / len(all_coords)
        center = [center_lat, center_lng]
    else:
        center = get_default_center()
    
    # Create layers for route groups (top 10)
    layers = []
    for i, group in enumerate(groups[:10]):
        rep_route = group.get('representative_route', {})
        coords = rep_route.get('coordinates', [])
        
        if not coords:
            continue
        
        # Sample coordinates for performance (every 5th point)
        sampled_coords = coords[::5] if len(coords) > 100 else coords

        safe_name = _safe_name(group, f'Route Group {i+1}')
        layer = {
            'name': group.get('name', f'Route Group {i+1}'),
            'show': i < 3,  # Show first 3 layers by default
            'routes': [{
                'coordinates': sampled_coords,
                'color': get_route_color(i),
                'weight': 4,
                'opacity': 0.7,
                'popup_html': f"""
                    <strong>{safe_name}</strong><br>
                    Distance: {rep_route.get('distance', 0) / 1000:.1f} km<br>
                    Elevation: {rep_route.get('elevation_gain', 0):.0f} m<br>
                    Uses: {group.get('frequency', 0)}
                """,
                'tooltip': safe_name
            }],
            'markers': []
        }
        layers.append(layer)

    return {
        'status': 'success',
        'center': center,
        'zoom': 12,
        'routes': [],  # Using layers instead
        'markers': [],
        'layers': layers
    }


def get_commute_map_data() -> Dict:
    """
    Generate map data for commute page.
    Shows commute routes with recommended route highlighted.
    """
    route_groups_data = load_route_groups()
    groups = route_groups_data.get('groups', [])
    
    # Filter for commute routes (routes with "commute" in name or type)
    commute_groups = [
        g for g in groups 
        if 'commute' in g.get('name', '').lower() or 
           g.get('route_type') == 'commute'
    ]
    
    if not commute_groups:
        # Fallback to first few groups
        commute_groups = groups[:5]
    
    if not commute_groups:
        return {
            'status': 'success',
            'center': get_default_center(),
            'zoom': 12,
            'routes': [],
            'markers': [],
            'layers': []
        }
    
    # Calculate center
    all_coords = []
    for group in commute_groups:
        rep_route = group.get('representative_route', {})
        coords = rep_route.get('coordinates', [])
        if coords:
            all_coords.extend(coords)
    
    if all_coords:
        center_lat = sum(c[0] for c in all_coords) / len(all_coords)
        center_lng = sum(c[1] for c in all_coords) / len(all_coords)
        center = [center_lat, center_lng]
    else:
        center = get_default_center()
    
    # Create layers for commute routes
    layers = []
    for i, group in enumerate(commute_groups[:5]):  # Limit to 5
        rep_route = group.get('representative_route', {})
        coords = rep_route.get('coordinates', [])
        
        if not coords:
            continue
        
        # Sample coordinates
        sampled_coords = coords[::5] if len(coords) > 100 else coords
        
        # Highlight first route (recommended)
        is_recommended = i == 0

        safe_name = _safe_name(group, f'Commute Route {i+1}')
        layer = {
            'name': group.get('name', f'Commute Route {i+1}'),
            'show': True,  # Show all commute routes
            'routes': [{
                'coordinates': sampled_coords,
                'color': get_route_color(i),
                'weight': 5 if is_recommended else 3,
                'opacity': 0.9 if is_recommended else 0.6,
                'popup_html': f"""
                    <strong>{safe_name}</strong><br>
                    {'<span class="badge bg-success">Recommended</span><br>' if is_recommended else ''}
                    Distance: {rep_route.get('distance', 0) / 1000:.1f} km<br>
                    Elevation: {rep_route.get('elevation_gain', 0):.0f} m<br>
                    Uses: {group.get('frequency', 0)}
                """,
                'tooltip': safe_name
            }],
            'markers': []
        }
        layers.append(layer)
    
    return {
        'status': 'success',
        'center': center,
        'zoom': 13,
        'routes': [],
        'markers': [],
        'layers': layers
    }


def get_planner_map_data() -> Dict:
    """
    Generate map data for planner page.
    Shows empty map for route planning.
    """
    return {
        'status': 'success',
        'center': get_default_center(),
        'zoom': 12,
        'routes': [],
        'markers': [],
        'layers': []
    }


def get_route_detail_map_data(route_id: str) -> Dict:
    """
    Generate map data for route detail page.
    Shows single route with full detail.
    """
    route_groups_data = load_route_groups()
    groups = route_groups_data.get('groups', [])
    
    # Find route by ID
    route_group = next((g for g in groups if g['id'] == route_id), None)
    if not route_group:
        return {
            'status': 'error',
            'message': 'Route not found'
        }
    
    rep_route = route_group.get('representative_route', {})
    coords = rep_route.get('coordinates', [])
    
    if not coords:
        return {
            'status': 'error',
            'message': 'Route has no coordinates'
        }
    
    # Calculate center
    center_lat = sum(c[0] for c in coords) / len(coords)
    center_lng = sum(c[1] for c in coords) / len(coords)
    center = [center_lat, center_lng]
    
    # Create single route (no layers needed)
    safe_name = _safe_name(route_group, 'Route')
    route = {
        'coordinates': coords,
        'color': '#0B6FA6',
        'weight': 4,
        'opacity': 0.8,
        'popup_html': f"""
            <strong>{safe_name}</strong><br>
            Distance: {rep_route.get('distance', 0) / 1000:.1f} km<br>
            Elevation: {rep_route.get('elevation_gain', 0):.0f} m<br>
            Uses: {route_group.get('frequency', 0)}
        """,
        'tooltip': safe_name
    }
    
    # Add start/end markers
    markers = [
        {
            'position': coords[0],
            'icon': {'color': 'green'},
            'popup_html': '<strong>Start</strong>',
            'tooltip': 'Start'
        },
        {
            'position': coords[-1],
            'icon': {'color': 'red'},
            'popup_html': '<strong>End</strong>',
            'tooltip': 'End'
        }
    ]
    
    return {
        'status': 'success',
        'center': center,
        'zoom': 14,
        'routes': [route],
        'markers': markers,
        'layers': []
    }


def get_route_color(index: int) -> str:
    """Get color for route by index (Brand Book route palette; identity
    hues only, never the verdict green/red)."""
    colors = [
        '#0B6FA6',  # Cobalt
        '#1F8A8A',  # Teal
        '#7A4FA0',  # Purple
        '#E8702A',  # Orange
        '#A8457E',  # Magenta
        '#C98A1D',  # Amber
        '#8A5A3C',  # Brown
        '#5B7686',  # Slate
    ]
    return colors[index % len(colors)]


