// Legacy saved panel links use a hash route.
if (location.hash.startsWith('#/')) {
    location.replace('/login' + location.search + location.hash);
}
