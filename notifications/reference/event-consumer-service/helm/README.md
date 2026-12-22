This is the Helm chart for the Event Consumer Service. It deploys the service
pods, the channel-pool autoscaler (on by default), the Job that applies the
RabbitMQ queue policies, and an optional Contour `HTTPProxy` for clients outside
the cluster.

The chart does not install with its default values: it needs a RabbitMQ
broker, its management API, and Secrets you create first. The operator guide
describes each step:

- [Deployment](../docs/service/docs/deployment.md): prerequisites, the Secrets
  to create, a minimal values file, install, checks and uninstall.
- [Configuration](../docs/service/docs/configuration.md): the chart settings
  and their defaults.

The operator guide is also published as a versioned site at https://docs.omniverse.nvidia.com/ovstorage/event-consumer-service/1.13.0/index.html.

The chart's [values.yaml](event-consumer-service/values.yaml) documents each
setting.
