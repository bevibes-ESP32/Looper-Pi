#include <jack/jack.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct {
    atomic_uint_fast64_t count;
    atomic_uintptr_t client;
    atomic_int active;
    pthread_mutex_t lock;
    char error[256];
} looper_xrun_monitor_t;

static void set_error(looper_xrun_monitor_t *monitor, const char *message) {
    snprintf(monitor->error, sizeof(monitor->error), "%s", message);
}

static int xrun_callback(jack_nframes_t _frames, void *argument) {
    looper_xrun_monitor_t *monitor = argument;
    atomic_fetch_add(&monitor->count, 1);
    return 0;
}

static void shutdown_callback(void *argument) {
    looper_xrun_monitor_t *monitor = argument;
    atomic_store(&monitor->active, 0);
    atomic_store(&monitor->client, 0);
}

static int open_client(looper_xrun_monitor_t *monitor) {
    jack_status_t status = 0;
    jack_client_t *client = jack_client_open(
        "LooperPiXrunMonitor",
        JackNoStartServer,
        &status
    );
    if (client == NULL) {
        char message[128];
        snprintf(message, sizeof(message), "Could not open JACK xrun client (status %u)", status);
        set_error(monitor, message);
        return -1;
    }
    if (jack_set_xrun_callback(client, xrun_callback, monitor) != 0) {
        jack_client_close(client);
        set_error(monitor, "Could not register JACK xrun callback");
        return -1;
    }
    jack_on_shutdown(client, shutdown_callback, monitor);
    if (jack_activate(client) != 0) {
        jack_client_close(client);
        set_error(monitor, "Could not activate JACK xrun client");
        return -1;
    }
    atomic_store(&monitor->client, (uintptr_t)client);
    atomic_store(&monitor->active, 1);
    return 0;
}

static int ensure_client(looper_xrun_monitor_t *monitor) {
    if (
        atomic_load(&monitor->active)
        && atomic_load(&monitor->client) != 0
    ) {
        return 0;
    }
    pthread_mutex_lock(&monitor->lock);
    int result = 0;
    if (
        !atomic_load(&monitor->active)
        || atomic_load(&monitor->client) == 0
    ) {
        result = open_client(monitor);
    }
    pthread_mutex_unlock(&monitor->lock);
    return result;
}

looper_xrun_monitor_t *looper_xrun_create(char *error, size_t error_size) {
    looper_xrun_monitor_t *monitor = calloc(1, sizeof(*monitor));
    if (monitor == NULL) {
        snprintf(error, error_size, "Could not allocate JACK xrun monitor");
        return NULL;
    }
    atomic_init(&monitor->count, 0);
    atomic_init(&monitor->client, 0);
    atomic_init(&monitor->active, 0);
    pthread_mutex_init(&monitor->lock, NULL);
    if (open_client(monitor) != 0) {
        snprintf(error, error_size, "%s", monitor->error);
        pthread_mutex_destroy(&monitor->lock);
        free(monitor);
        return NULL;
    }
    error[0] = '\0';
    return monitor;
}

int looper_xrun_status(
    looper_xrun_monitor_t *monitor,
    uint64_t *count,
    char *error,
    size_t error_size
) {
    if (monitor == NULL || count == NULL) {
        snprintf(error, error_size, "Invalid JACK xrun monitor");
        return -1;
    }
    if (ensure_client(monitor) != 0) {
        snprintf(error, error_size, "%s", monitor->error);
        return -1;
    }
    *count = atomic_load(&monitor->count);
    error[0] = '\0';
    return 0;
}

int looper_xrun_reset(looper_xrun_monitor_t *monitor) {
    if (monitor == NULL) {
        return -1;
    }
    atomic_store(&monitor->count, 0);
    return 0;
}

void looper_xrun_destroy(looper_xrun_monitor_t *monitor) {
    if (monitor == NULL) {
        return;
    }
    jack_client_t *client = (jack_client_t *)atomic_load(&monitor->client);
    if (client != NULL) {
        jack_client_close(client);
    }
    pthread_mutex_destroy(&monitor->lock);
    free(monitor);
}
