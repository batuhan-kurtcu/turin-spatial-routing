const cafeKind = document.getElementById('cafe-kind');
const cafeStatus = document.getElementById('cafe-status');
const cafeResults = document.getElementById('cafe-results');
const cafeFinishButton = document.getElementById('cafe-finish');
let cafeRoute = null;
let cafeSearch = 0;

function resetCafeSearch() {
  cafeSearch += 1;
  cafeResults.replaceChildren();
  cafeStatus.textContent = '';
}

function setCafeRoute(route) {
  cafeRoute = route;
  cafeFinishButton.disabled = !route;
  resetCafeSearch();
}

function getCafeLocation() {
  return new Promise(resolve => {
    if (!navigator.geolocation) {
      resolve(null);
      return;
    }
    navigator.geolocation.getCurrentPosition(
      ({ coords }) => resolve({ lat: coords.latitude, lng: coords.longitude }),
      () => resolve(null),
      { timeout: 6000, maximumAge: 30000 }
    );
  });
}

function renderCafes(places, kind) {
  for (const place of places) {
    const item = document.createElement('li');
    const name = document.createElement('strong');
    name.textContent = place.name;
    const details = document.createElement('p');
    const category = kind === 'coffee' ? 'Café' : place.aperitivo ? 'Aperitivo' : 'Aperitivo unconfirmed';
    const hours = place.hours === 'open' ? 'Expected open at arrival' : 'Hours unknown';
    details.textContent = `${place.walking_minutes} min walk · ${category} · ${hours}`;

    const reviews = document.createElement('a');
    const search = new URLSearchParams({
      api: '1',
      query: `${place.name} ${place.coordinates.join(',')}`,
    });
    reviews.href = `https://www.google.com/maps/search/?${search}`;
    reviews.target = '_blank';
    reviews.rel = 'noopener noreferrer';
    reviews.textContent = 'See reviews on Google Maps';
    item.append(name, details, reviews);
    cafeResults.append(item);
  }
}

async function searchCafes(nearFinish) {
  resetCafeSearch();
  const search = cafeSearch;
  const kind = cafeKind.value;
  let origin;
  let arrivalSeconds = 0;
  let area;

  if (nearFinish) {
    if (!cafeRoute) return;
    const [lat, lng] = cafeRoute.coordinates[cafeRoute.coordinates.length - 1];
    origin = { lat, lng };
    arrivalSeconds = cafeRoute.time_seconds;
    area = 'Near the finish';
  } else {
    cafeStatus.textContent = 'Finding your location…';
    const position = await getCafeLocation();
    if (search !== cafeSearch) return;
    origin = position || startMarker?.getLatLng();
    area = position ? 'Near you' : 'Near your start marker';
    if (!origin) {
      cafeStatus.textContent = 'Allow location or set a start marker to look nearby.';
      return;
    }
  }

  cafeStatus.textContent = 'Finding places within an 8-minute walk…';
  const params = new URLSearchParams({
    lat: origin.lat,
    lon: origin.lng,
    kind,
    arrival_in_seconds: arrivalSeconds,
  });
  try {
    const response = await fetch(`/api/cafes?${params}`);
    const data = await response.json();
    if (search !== cafeSearch) return;
    if (!response.ok) {
      cafeStatus.textContent = data.message || 'Could not find places right now.';
      return;
    }
    cafeStatus.textContent = data.places.length ? area : 'No matches within an 8-minute walk.';
    renderCafes(data.places, kind);
  } catch {
    if (search === cafeSearch) cafeStatus.textContent = 'Could not connect to the server.';
  }
}

cafeKind.addEventListener('change', resetCafeSearch);
document.getElementById('cafe-nearby').addEventListener('click', () => searchCafes(false));
cafeFinishButton.addEventListener('click', () => searchCafes(true));
