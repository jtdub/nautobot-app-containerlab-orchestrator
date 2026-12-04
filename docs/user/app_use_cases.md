# Using the App

This document describes common use-cases and scenarios for this App.

## General Usage

### Review and download the YAML

After a build, the lab page has a "Topology YAML" tab. The tab shows the stored topology YAML as text. The "Download
YAML" button on the tab saves the file as `<lab>.clab.yml`. A lab with no build shows "This lab has no topology. Run
the Build Lab Topology job." and no button.

The tab shows a YAML of 1,000,000 characters or less. For a larger YAML, the tab shows the size and the button. Use
the button to get the file.

Each user with the view permission on the lab can read and download the YAML. The REST API gives the same file:

```bash
curl -H "Authorization: Token $TOKEN" -OJ "https://<nautobot>/api/plugins/containerlab-orchestrator/labs/<id>/topology/"
```

| Response | Cause |
|---|---|
| 200, `Content-Type: application/yaml` | The lab has a topology YAML. |
| 404, `Lab <lab> has no topology. Run the Build Lab Topology job first.` | The lab has no build. |
| 404, with other text | The user cannot view the lab, or the URL has `?format=yaml` or `?format=csv`. |
| 403 | The user has no `containerlab_orchestrator.view_lab` permission. |
| 406 | The `Accept` header allows only `application/yaml` or `text/csv`. Send no `Accept` header, or `*/*`. |

The labs REST API does not return `topology_yaml`, because the text can be large. Use the topology URL above.

### View the topology graph

The lab page has a "Topology" tab after the main tab. The tab draws one node for each node row of the lab. It draws one
line for each link of the stored topology YAML between two nodes that the graph shows.

| Node | What it shows |
|---|---|
| Green, "Running" | The container state is `running`. |
| Red, "Not running" | The container has another state, for example `exited`. |
| Grey, "Not inspected" | The node has no state. |
| Square, "Stub node" | The node is a stub node. Each other node is a circle. |

The Deploy Lab, Redeploy Lab, Inspect Lab, and Sync Labs jobs write the state. Destroy Lab clears it. A build keeps the
state of each node that it keeps, and a new node has no state.

The page reads the state when it loads. To see a new state, run Inspect Lab, then reload the page.

Put the mouse pointer on a node to see its name, kind, image, management IPv4 address, and state. An empty value shows
"None". Put the mouse pointer on a line to see its two interfaces, for example "leaf1:eth1 to spine1:eth1".

The graph moves the nodes for some seconds after it opens, then it stops. After that, a theme switch or a window
resize does not move a node.

Drag a node to move it. After the graph stops, the node stays where you drop it. Drag the background to move the graph.
Use the mouse wheel to zoom. The page does not keep the positions.

The node colors are the same in the light theme and in the dark theme. A screen reader gets the number of nodes and
links, and the node names of each state group. The Nodes table on the main tab gives the same values as text. This
helps a keyboard user and a user who cannot see the colors.

#### Who sees the graph

The graph needs the `containerlab_orchestrator.view_labnode` permission. It shows only the node rows that you can view,
the same as the Nodes table. A link to a node that you cannot view does not show, and the note counts it. The Topology
YAML tab still shows the full topology to each user who can view the lab.

#### Messages on the tab

| Message | Cause |
|---|---|
| `This lab has no topology. Run the Build Lab Topology job.` | The lab has no build. |
| `You do not have permission to view the nodes of this lab.` | You do not have `containerlab_orchestrator.view_labnode`. |
| `You cannot view any node of this lab.` | Your permission matches no node row of the lab. |
| `This lab has no nodes.` | The lab has no node rows. |
| `The app cannot read the topology YAML of this lab. Run the Build Lab Topology job again.` | The stored YAML is not valid YAML. Or the YAML, its `topology` part, or its `links` part has the wrong type. |
| `The topology YAML has <size>. The graph shows a topology YAML of 10,000,000 characters or less.` | The YAML has more than 10,000,000 characters. Use the "Download YAML" button on the Topology YAML tab to get the file. |
| `Links that the graph does not show: <count>.` | A link does not have two `node:interface` endpoints, or an endpoint names a node that the graph does not show. The graph shows the other links. |
| `The graph cannot load. The Nodes table on the main tab shows the same nodes.` | The browser cannot draw the graph with the ECharts library of Nautobot. |

The graph uses the ECharts library that Nautobot loads, so the page loads no script from another site.

### Start a lab job from the lab page

#### The buttons

The main tab of the lab page has a button for each lab job, in this order. The other tabs do not show them.

| Button | Job |
|---|---|
| Build | Build Lab Topology |
| Deploy | Deploy Lab |
| Redeploy | Redeploy Lab |
| Destroy | Destroy Lab |
| Inspect | Inspect Lab |

A button opens the run form of its job with the lab selected. Select "Run Job Now" to start the job. Destroy and
Redeploy ask you to confirm the WARNING of the job before the run form opens.

#### Who sees a button

A button shows only when its job accepts the user. The page uses the same checks as the job.

| Condition | Buttons |
|---|---|
| The job is on. The app turns on each job when you install the app. See "Turn on the job" of each job. | The button of that job |
| The user has `extras.run_job` for the job. | The button of that job |
| The user has `containerlab_orchestrator.view_lab` and `containerlab_orchestrator.change_lab` on the lab. | All five |
| The user is the owner of the lab, or a superuser. | Build, Deploy, Redeploy, and Destroy |

A user who is not the owner and not a superuser sees only Inspect. A lab with no owner shows Build, Deploy, Redeploy, and Destroy only to a
superuser. The buttons do not need `extras.view_job`.

#### When a button is disabled

A disabled button shows the reason when you put the mouse pointer on it. A disabled button gets no keyboard focus, so
this table gives each reason.

| Button | Enabled when the lab is | Reason when the lab is Planned |
|---|---|---|
| Build | Each status | (none) |
| Deploy | Built, Destroyed, or Failed | "Lab lab-a is Planned. Only a Built, Destroyed, or Failed lab can deploy." |
| Redeploy | Deployed or Failed | "Lab lab-a is Planned. Only a Deployed or Failed lab can redeploy." |
| Destroy | Deployed or Failed | "Lab lab-a is Planned. Only a Deployed or Failed lab can destroy." |
| Inspect | Built, Deployed, Failed, or Destroyed | "Lab lab-a is Planned. The job inspects only a Built, Deployed, Failed, or Destroyed lab." |

While the lab is busy, each button is disabled with "A lab job of this lab runs.". When the status also disables a
button, the button shows the status reason.

#### A busy lab

A lab is busy when a Build Lab Topology, Deploy Lab, Redeploy Lab, Destroy Lab, or Inspect Lab job of the lab is not
done. Only a job result of the last 6 hours makes the lab busy. Sync Labs uses the same rule. Reload the page after the
job ends.

The busy rule is only on the lab page. A job that starts from Jobs > Jobs, from a schedule, or from the REST API does
not check it. A queued job does not make the lab busy until a worker starts it.

When two lab jobs of a lab run at the same time, the result depends on the job that writes first:

- A second Destroy Lab calls the host. If the first Destroy Lab writes first, the second fails with `Lab <lab> changed
  its status while the job ran, so the job did not set Destroyed. ...`.
- A Build Lab Topology during a Deploy Lab of a Built or Failed lab succeeds. The Deploy Lab ends with the warning
  `Lab <lab> got a new build during the deploy. ...`. Then redeploy the lab.
- For a Destroyed lab, the build sets Built. Then the Deploy Lab fails with `Lab <lab> changed its status while the job
  ran, so the job did not set Deployed. ...`.
- In each other pair, one job can fail at its check with a message, or both jobs can succeed. See "Inspect during
  another job".

#### A stale result

After a worker stops, a job result can stay Running. The buttons stay disabled until the result is 6 hours old. In
that time, a user with `extras.view_job` can start the job from Jobs > Jobs. An administrator with
`extras.delete_jobresult` can also delete the stale result under Jobs > Job Results.

#### Schedules and approval

The run form can also schedule the job. A scheduled run has no job result until it starts, so the busy rule does not
see it. On a site with an approval workflow for the job, "Run Job Now" sends the run to approval. That run has no job
result until it starts. When the job runs, it checks the status of the lab and the access of the user again.

## Use-cases and common workflows

### Add a containerlab host

A lab runs on one containerlab host, a server that runs clab-api-server. An administrator sets up the host and adds
it in Nautobot. See [Set up a containerlab host](../admin/install.md#set-up-a-containerlab-host) and
[Add a host in Nautobot](../admin/install.md#add-a-host-in-nautobot).

### Map devices to containerlab nodes

A node mapping tells the topology builder how to make a containerlab node from a device. It gives the containerlab
kind, the image, and the other node settings. Its interface table gives the container name of each physical
interface.

#### How the builder selects a mapping

For each device of a lab, the builder uses the first mapping that matches, in this order:

1. The mapping of the Device Type of the device.
2. The mapping of the Platform of the device.
3. The default mapping.

A mapping is for one Device Type or for one Platform, not for both. A Device Type or a Platform has at most one
mapping. Use a Device Type mapping when one model needs other settings than the other devices of its Platform.

#### The default mapping

The `default_node_mapping` setting gives the default mapping. See
[App Configuration](../admin/install.md#app-configuration). The default value is the kind `linux` with the image
`alpine:latest`. The setting must have a `kind` and an `image`, and no other key. The default mapping has no
interface table and no config source. So the default config source of the lab applies. See
[Startup configs](#startup-configs).

The builder reads the setting only for a device that no mapping matches. If the setting is not valid, the build
fails with one of these messages:

- "The default_node_mapping setting must be a dict with a kind and an image."
- "The default_node_mapping setting is not valid: `<key>`: `<message>`"
- "The default_node_mapping setting has an unknown key: `<keys>`."

#### Add a node mapping

1. Go to **Containerlab > Node Mappings**. Add a node mapping.
2. Select a Device type or a Platform.
3. Enter the kind and the image. Set the other fields only when the node needs them.
4. In "Interface Mappings", add one row for each cabled interface. Use "Add another interface" for each new row.
5. Save the mapping.

A mapping with no target, or with two targets, does not save. The form shows "Set a Device Type or a Platform." or
"Set a Device Type or a Platform, but not both."

| Field | Rules |
| --- | --- |
| Kind | The containerlab kind, for example `ceos`. Use lowercase letters, digits, `_`, and `-`. Start with a letter. The app does not check that containerlab has the kind. |
| Image | The container image, with no space. The host must have the image before the deploy. See [Before the deploy](#before-the-deploy). |
| Type | The containerlab node type, if the kind needs one. Leave it empty for the default type of the kind. |
| Environment variables | A JSON object of strings, for example `{"INTFTYPE": "et"}`. The values are not secret. The REST API, GraphQL, the change log, and webhooks show them. |
| CPU | The number of CPUs, 0.01 or more, with two decimal places at most. |
| Memory | A number and a unit, for example `512mb` or `1Gb`. |
| Overrides | A JSON object of other containerlab node keys. See [Overrides](#overrides). |
| Config source, Config template | The startup config of the node. See [Startup configs](#startup-configs). |
| Rename interfaces | On by default. Clear it to keep the physical interface names in a Golden Config text. See [Interface rename](#interface-rename). |

The builder drops each value that holds `$` or `{{`, and it gives a warning. containerlab would replace such a value
with data from the host before it reads the topology. The builder also drops the env entry `__IMPORT_ENVS`. A kind
that holds `$` or `{{` makes the build fail.

#### Overrides

The builder merges these keys of "Overrides" into the node. A dict merges into a dict at each level.

`image`, `type`, `env`, `cpu`, `memory`, `cpu-set`, `shm-size`, `labels`, `image-pull-policy`, `startup-delay`

The builder drops each other key, and it gives the warning "Mapping `<mapping>`: the overrides keys `<keys>` are
not allowed. The builder dropped them." So `binds`, `exec`, `kind`, `mgmt-ipv4`, and `startup-config` have no effect.

!!! warning
    Some containerlab keys, for example `binds` and `exec`, run on the containerlab host. The builder drops them, but
    a user who can change a mapping changes the nodes of each lab that uses it. Give the add and change permissions
    on node mappings only to users that you trust.

#### The interface table

Each row of the interface table has a physical name and a container name:

- "Physical name" is the name of the interface in Nautobot, for example `GigabitEthernet0/0/0/0`. The match is exact
  and case-sensitive.
- "Container name" is the name that containerlab uses in the link, for example `Gi0-0-0-0`. It must have no space.

Two rows of one mapping cannot have the same physical name or the same container name. The form then shows "Fix
the errors in the interface rows.", and the rows show "Please correct the duplicate values below.". Names that differ
only in case or accent can also give "Two interface rows have the same name. Names that differ only in case or
accent count as the same name."

The builder uses the table for the cabled interfaces of each device. To rename the interfaces in a Golden Config
text, the builder uses the same rows. See [Interface rename](#interface-rename).

On the mapping page, the "Interface Mappings" panel shows the rows. Click "Edit interfaces" to change them.

#### Fallback names

A cabled interface with no row gets the next free `eth<N>` name, from `eth1`. The builder skips each name that the
table already uses. The build gives a warning for each such interface:

"Device `<device>`, interface `<interface>`: the interface table has no row. The `<kind>` node uses `<name>`.
Mapping: `<mapping>`."

The fallback names follow the order of the interface names, not the port numbers. So when only `Ethernet3` has a
cable, it gets `eth1`. A device of the default mapping gets fallback names for each cabled interface.

The fallback names work only for kinds that accept `eth<N>`, for example `linux`, `ceos`, and `cisco_iol`. For
`cisco_xrd` and `nokia_srlinux`, add a row for each cabled interface, or the deploy fails.

If two interfaces of one device have the same name, the second one gets no container name and a warning.

#### The Node Mappings panel

The Device Type page and the Platform page have a "Node Mappings" panel. It shows the mapping of that Device Type or
that Platform. An empty panel means that no mapping is for that object, or that you cannot view node mappings.

#### Permissions

| Task | Permissions |
| --- | --- |
| See the node mappings and the Node Mappings panel | `containerlab_orchestrator.view_nodemapping` |
| See the interface table of a mapping | `containerlab_orchestrator.view_interfacemapping` |
| Add a mapping | `containerlab_orchestrator.add_nodemapping`, `dcim.view_devicetype`, `dcim.view_platform` |
| Change a mapping and its interface table | `containerlab_orchestrator.change_nodemapping`, `dcim.view_devicetype`, `dcim.view_platform` |
| Delete a mapping and its interface table | `containerlab_orchestrator.delete_nodemapping` |

The form saves the interface rows with the permissions of the node mapping. The rows need no add, change, or delete
permission of their own.

#### Examples

Each example is one mapping, for the Platform of the devices. The first rows give the fields. The other rows give
the interface table. The Cisco and Arista images are not public. Get each image from the vendor. For IOL, build the
image from the IOL binary with vrnetlab. Load each image on each host.

##### Cisco IOS XR

| Field or physical name | Value or container name |
| --- | --- |
| Kind | `cisco_xrd` |
| Image | `xrd-control-plane:<version>` |
| `GigabitEthernet0/0/0/0` | `Gi0-0-0-0` |
| `GigabitEthernet0/0/0/1` | `Gi0-0-0-1` |
| `GigabitEthernet0/0/0/2` | `Gi0-0-0-2` |

XRd accepts only `Gi0-0-0-<N>` names in a link. In the node, `Gi0-0-0-0` is `GigabitEthernet0/0/0/0`. The kinds
`xrd` and `cisco_xrd` are the same kind. A Golden Config source puts `Gi0-0-0-<N>` names in the config, and XR does
not accept them. For XRd, use a Jinja2 template that writes the physical names of the device.

##### Cisco IOS

| Field or physical name | Value or container name |
| --- | --- |
| Kind | `cisco_iol` |
| Image | `vrnetlab/cisco_iol:17.12.01` |
| `Ethernet0/1` | `Ethernet0/1` |
| `Ethernet0/2` | `Ethernet0/2` |
| `Ethernet0/3` | `Ethernet0/3` |
| `Ethernet1/0` | `Ethernet1/0` |

IOL accepts `Ethernet<slot>/<port>`, `e<slot>/<port>`, or `eth<N>`, with a slot from 0 to 9 and a port from 0 to 3.
`Ethernet0/0` is the management interface. A row for `Ethernet0/0` fails the deploy. Mark `Ethernet0/0` as
management only in Nautobot, so that the builder skips its cable. containerlab uses the same port for `Ethernet0/1`
and `eth1`. So do not mix rows and fallback names on one IOL node.

##### Arista EOS

| Field or physical name | Value or container name |
| --- | --- |
| Kind | `ceos` |
| Image | `ceos:4.37.0F` |
| `Ethernet1` | `eth1` |
| `Ethernet2` | `eth2` |
| `Ethernet3` | `eth3` |

cEOS accepts `eth<N>` names in a link. In the node, `eth1` is `Ethernet1`. For a breakout port, use `_`: `eth1_1` is
`Ethernet1/1`. To use `et<N>` names, set the environment variable `INTFTYPE` to `et`. The kinds `ceos` and
`arista_ceos` are the same kind.

cEOS has no `Ethernet<N>` alias. Do not use `Ethernet1` as a container name. The `EosIntfMapping.json` file of
containerlab needs `binds`, which the builder drops. Use the interface table.

If the physical port numbers are the same as the cEOS port numbers, clear "Rename interfaces" for a Golden Config
source. See [Interface rename](#interface-rename).

##### Nokia SR Linux

| Field or physical name | Value or container name |
| --- | --- |
| Kind | `nokia_srlinux` |
| Image | `ghcr.io/nokia/srlinux:<version>` |
| `ethernet-1/1` | `ethernet-1/1` |
| `ethernet-1/2` | `ethernet-1/2` |
| `ethernet-1/3` | `ethernet-1/3` |

SR Linux accepts `ethernet-<L>/<P>` and `e<L>-<P>` names in a link. `ethernet-1/1` and `e1-1` are the same port. For
a breakout port, use `ethernet-<L>/<P>/<C>` or `e<L>-<P>-<C>`. The kinds `srl` and `nokia_srlinux` are the same
kind. The image is public, but the host must have it before the deploy.

### Make a lab

A lab is a set of devices on one containerlab host, with a management subnet. The Build Lab Topology job makes the
containerlab topology of the lab from these devices.

#### Add a lab

1. Go to **Containerlab > Labs**. Add a lab.
2. Enter the name. Select the host.
3. Select the devices. See [Select the devices](#select-the-devices).
4. Enter the management subnet, for example `10.250.250.0/24`. See [The management subnet](#the-management-subnet).
5. Select the default config source. See [Startup configs](#startup-configs) and [Golden Config](#golden-config).
6. Save the lab.

#### The name

| Rule | Message |
| --- | --- |
| The name has 1 to 128 letters, digits, `_`, or `-`. | "Use 1 to 128 letters, digits, "_", or "-"." |
| Two labs on one host cannot have the same name. The check ignores case, so `DC1` and `dc1` are the same name. | "A lab with this name already exists on this host." |
| The name starts with a letter or a digit. The form accepts a name that starts with `_` or `-`, but the build fails. | "Start the lab name with a letter or a digit, so that containerlab accepts it." |

Two labs on different hosts can have the same name.

#### The owner and the status

When you save a new lab, Nautobot makes you the owner of the lab, and gives it the Planned status. The form has no
owner field and no status field. The lab jobs change the status. Only the owner or a superuser can build the lab. See
[Who can build a lab](#who-can-build-a-lab).

If labs cannot have the Planned status, the new lab does not save. The form shows "The Planned status is not
available for labs. Ask an administrator to add it."

#### Select the devices

A lab has three device sources. The build uses each device that one or more sources select. So the sources add up,
and a device that two sources select gives one node.

| Field | Rules |
| --- | --- |
| Devices | Select each device. |
| Dynamic Group | Select a Dynamic Group of devices. The form lists only the groups of devices. |
| Device filter | A JSON object of Device filter fields and values, for example `{"role": ["leaf"]}`. |

The build reads the Dynamic Group and the device filter again at each build. So a device that joins the group or
matches the filter after the save is in the next build.

The form rejects a device filter with an unknown field or a bad value. Each message starts with the filter field,
for example "`<field>`: Unknown filter field.". The build fails with one of these messages:

- "`<group>`: This group selects all devices." For example, a group with no filter selects all devices.
- "The device filter, the Dynamic Group, and the devices of lab `<lab>` select no device."
- "You cannot view `<count>` of the devices that lab `<lab>` selects."

#### The Devices panel

The lab page has a "Devices" panel. It shows only the devices of the "Devices" field. It does not show the devices of
the Dynamic Group or of the device filter. After a build, the "Nodes" table shows each node of the topology.

#### The management subnet

The management subnet is the IPv4 network of the management interface of each node.

- Use a unicast network from /8 to /30, with no host bits.
- The gateway gets the first address after the network address, for example `10.250.250.1`.
- The nodes get the next addresses, from `10.250.250.2`.
- The subnet has room for its number of addresses minus 3. So a /24 has room for 253 nodes, and a /30 for 1 node.

When you change the subnet of a lab after a build, the form counts the node rows of the last build. If the new subnet
has no room for them, the form shows "Node addresses in the subnet: `<room>`. Nodes in the lab: `<count>`. Use a
larger subnet."

### What the topology holds

The Build Lab Topology job writes the topology. The "Topology YAML" tab shows it. See
[Review and download the YAML](#review-and-download-the-yaml).

#### Nodes

The topology has one node for each selected device. It also has one [stub node](#stub-nodes) for each device at the
far end of a cable outside the lab. The node mapping of a device gives the node keys. The builder adds only the
allowed keys of "Overrides". See [Map devices to containerlab nodes](#map-devices-to-containerlab-nodes) and
[Overrides](#overrides).

The node name comes from the device name:

- Each run of characters that are not letters, digits, `_`, `.`, or `-` becomes one `-`. So `leaf 1/a` becomes
  `leaf-1-a`.
- The builder removes each `_`, `.`, and `-` at the start of the name.
- The builder cuts the name to 63 characters.
- A device with no letter or digit in its name gets `device-<id>`. `<id>` is the first 8 characters of the device ID.
- Two devices can give one name, for example `leaf 1` and `LEAF/1`, because the check ignores case. The builder
  puts the devices in order of name. The first device keeps the name. Each other device gets the next free suffix,
  `-2`, `-3`, and so on.

#### Management addresses

The management network of the topology has the name `clab-<lab>` and the subnet of the lab. Each node gets one
address, from `.2`. The order is the device nodes in order of the device name, then the stub nodes. So a new device
can change the address of other nodes at the next build.

If the subnet has no address for each node, the build fails with "Node addresses in the subnet: `<room>`. Nodes in
the topology: `<count>`. Use a larger subnet." The count includes the stub nodes.

#### Links

The topology has one link for each cable between two selected devices. Each end of the link is
`<node>:<container name>`. The container name comes from the interface table of the node mapping, or it is a fallback
name. See [The interface table](#the-interface-table) and [Fallback names](#fallback-names).

#### Skipped cables

The builder skips some cables, and gives one warning for each skipped cable. The job log shows the warnings. Each
warning has the form "Device `<device>`, interface `<interface>`: `<text>`".

| Cause | Text |
| --- | --- |
| One end of the cable is management only. | "the cable is on a management-only interface. The builder skipped it." |
| The cable has no far end. | "the cable has no far end. The builder skipped it." |
| The cable has more than one far end, for example a breakout cable. | "the cable has more than one far end. The builder skipped it." |
| The far end is not an interface, for example a front port or a circuit termination. | "the cable goes to a `<type>`, not to an interface. The builder skipped it." |
| The far interface is on a module that is in no module bay. | "the cable goes to an interface with no device. The builder skipped it." |
| The far device is outside the lab, and you cannot view it. | "the cable goes to a device that you cannot view. The builder skipped it." |
| The interface has no container name, for example a second interface with the same name. | "the interface has no container name. The builder skipped its cable." |
| The container name has `$` or `{{`. | "the container name has a $ variable or a Go template action, which containerlab replaces before it reads the topology. The builder skipped its cable." |

#### Stub nodes

A cable from a selected device to a device outside the lab gives a stub node. The stub node stands for the far
device, so the interface of the selected device gets a link.

- Each far device gets one stub node, with the name `stub-<far device>`. The builder changes the far device name
  as for a device node, but it keeps a `_`, `.`, or `-` at the start. The 63 characters include `stub-`.
- A stub node has the kind `linux` and the image of the `stub_node_image` setting. See
  [App Configuration](../admin/install.md#app-configuration).
- The stub interfaces are `eth1`, `eth2`, and so on, in the order of the interface names of the far device.
- In the "Nodes" table, a stub node has no device, and the "Stub" column shows it.

To make the far device a full node, add it to the lab. If the `stub_node_image` setting is not valid, a build with a
stub node fails with "The stub_node_image setting is not valid: `<reason>`".

#### The device limit

The `max_lab_devices` setting limits the number of devices that a lab selects. See
[App Configuration](../admin/install.md#app-configuration). A build of a lab with more devices fails with "Lab
`<lab>` selects `<count>` devices. The max_lab_devices setting allows `<limit>`. Select fewer devices, or ask an
administrator to raise the limit."

The stub nodes do not count for the limit, but each stub node needs an address. So a lab inside the limit can still
fail with the "Nodes in the topology" message. If the setting is not valid, each build fails with "The
max_lab_devices setting must be an integer of 1 or more."

### Build a lab

The Build Lab Topology job builds the containerlab topology of a lab from Nautobot data. It stores the topology YAML,
the build time, and one node row for each node on the lab.

#### Turn on the job

The app turns on the job when you install the app. If an administrator turned the job off, do these steps:

1. Open Jobs > Jobs, and edit the job "Build Lab Topology" in the group "Containerlab Orchestrator".
2. Select "Enabled", and save the job.

Give each user who builds labs the permissions in the table below.

| Permission | Reason |
|---|---|
| `extras.view_job` | The user finds the job under Jobs > Jobs. |
| `extras.run_job` | The user runs the job. |
| `extras.view_jobresult` | The user opens the job result. |
| `extras.view_joblogentry` | The user reads the job log, with the warnings and the errors. |
| `containerlab_orchestrator.view_lab` | The user selects the lab, and the job checks it. |
| `containerlab_orchestrator.change_lab` | The job checks it before the build. |
| `containerlab_orchestrator.view_labnode` | The user sees the node rows on the lab page. |
| `dcim.view_device` | The build uses only the devices that the user can view. |

The user must also be the owner of the lab, or a superuser.

#### Who can build a lab

The job checks the job user in this order. The first check that fails stops the job, and the lab does not change.

| Check | Message |
|---|---|
| The user can view the lab. | "You cannot build this lab." The message does not name the lab. |
| The user is the owner of the lab, or a superuser. | "Only the owner of lab <lab> or a superuser can build it." |
| The user has the change permission on the lab. | "You need the change permission on lab <lab> to build it." |

A lab with no owner, for example after Nautobot deletes the owner account, can get a build from a superuser only.
The build also uses the view permission of the job user on devices. If the user cannot view some selected devices,
the build fails.
The table in "Turn on the job" gives each permission that a builder needs.

#### What a build changes

- A Planned, Built, or Destroyed lab gets the Built status. A Deployed or Failed lab keeps its status.
- A node row matches a node by its name, with a case-sensitive match. A kept row keeps its state and container ID.
- The build deletes each node row whose name is not in the new topology.
- The setting `max_lab_devices` limits the number of selected devices. Stub nodes do not count.

The build reads Nautobot data with no lock, and then writes the lab in one short transaction. If a save of the lab
row occurs during the build, the build fails with "Lab <lab> changed during the build. Run the job again." A change
to a device, a cable, a node mapping, or a config during the build does not make the build fail. Run the job again
to get such a change into the topology YAML.

#### The job log

The job log shows one line at the warning level for each builder warning, for example a skipped cable or a node with
no startup config. It shows one line at the failure level for each error, as `<field>: <message>` for a field error.
A successful build ends with one summary line. The job result holds only the node, link, and warning counts.

### Deploy a lab

The Deploy Lab job deploys the stored topology YAML of a lab to the containerlab host of the lab. It sets the lab
status, and it writes the state, the container ID, and the management address of each node row.

#### Turn on the job

The app turns on the job when you install the app. If an administrator turned the job off, do these steps:

1. Open Jobs > Jobs, and edit the job "Deploy Lab" in the group "Containerlab Orchestrator".
2. Select "Enabled", and save the job.

Give each user who deploys labs the permissions in the table below.

| Permission | Reason |
|---|---|
| `extras.view_job` | The user finds the job under Jobs > Jobs. |
| `extras.run_job` | The user runs the job. |
| `extras.view_jobresult` | The user opens the job result. |
| `extras.view_joblogentry` | The user reads the job log, with the warnings and the errors. |
| `containerlab_orchestrator.view_lab` | The user selects the lab, and the job checks it. |
| `containerlab_orchestrator.change_lab` | The job checks it before the deploy. |
| `containerlab_orchestrator.view_labnode` | The user sees the node state on the lab page. |

The user must also be the owner of the lab, or a superuser. The job reads the host credentials from the Secrets Group
of the host, so the user needs no permission on secrets.

#### Before you use the job in production

The job has no test on a live clab-api-server yet. All its tests use a mocked host. An administrator does this check
one time for each host:

1. Build a lab of two `linux` nodes, and pull `alpine:latest` on the host.
2. Run Deploy Lab. Make sure that the lab is Deployed, and that the two node rows have the state `running`.
3. Remove an image from the host. Then build and deploy a second lab that uses it. Make sure that the job stops with
   the list of the missing images.
4. Run Deploy Lab on the first lab again. Make sure that the job fails with the 409 message, and that the status does
   not change.

#### Who can deploy a lab

The job checks the job user in this order. The first check that fails stops the job. The lab does not change, and
the job makes no call to the host.

| Check | Message |
|---|---|
| The user can view the lab. | "You cannot deploy this lab." The message does not name the lab. |
| The user is the owner of the lab, or a superuser. | "Only the owner of lab <lab> or a superuser can deploy it." |
| The user has the change permission on the lab. | "You need the change permission on lab <lab> to deploy it." |

A lab with no owner can get a deploy from a superuser only.

#### Before the deploy

Only a Built, Destroyed, or Failed lab with a stored topology YAML can deploy. A Planned or Deployed lab stops the job.
If the lab name changed after the build, run the Build Lab Topology job again.

Before the deploy call, the job reads the image list of the host. If the host does not have the image of a node, the
job stops, and the status does not change. The message lists each missing image with its nodes. The job also stops
for a public image that containerlab can pull, and for a node with `image-pull-policy`. Pull each image on the host,
then run the job again.

The job compares the image names in a normal form:

- `index.docker.io/` becomes `docker.io/`.
- A name with no registry gets `docker.io/`. A Docker Hub name with no path gets `library/`.
- A name with no tag and no digest gets the tag `latest`. A name with a digest drops its tag.

So `alpine` matches `alpine:latest` and `docker.io/library/alpine:latest`. A Podman image built on the host is
`localhost/<name>`, and it does not match the node image `<name>`. If the job reports an image that the host has,
write the full image name in the node mapping, or pull the image with the exact name of the topology.

#### What a deploy changes

| Result | Lab status |
|---|---|
| The deploy call returns. | Deployed. Each node row gets the state, the container ID, and the management address from the host. A row with no container gets an empty state and container ID, and the address of the build. The stored inspect result gets the container list. |
| The inspect call fails, or the soft time limit stops it. | Deployed. The node rows get an empty state and container ID, and the address of the build. The stored inspect result gets `{}`. A failed inspect call gives a warning. |
| The deploy call gives HTTP 500 or more, or a read timeout. | Failed. After a read timeout, the lab state on the host is unknown. The stored inspect result gets `{}`. |
| The deploy call gives HTTP 409, another HTTP error, or a connection error. | No change. |
| A check, the image list call, a missing image, or the soft time limit stops the job before the deploy call. | No change. |
| The soft time limit stops the deploy call. | Failed. The lab state on the host is unknown. The stored inspect result gets `{}`. |
| The hard time limit stops the job. | No change. The lab can run on the host. A next run gets HTTP 409. Run Inspect Lab to correct the status. |
| The lab is deleted during the deploy. | None. The lab can still run on the host. |

A container with no node row gives a warning. A tool container, such as SSHX or GoTTY, is one. A management address
that is not the address of the build gives a warning.

A 409 means that the host already has a lab of this name, or that another operation of the lab runs. The job does
not replace the lab. Wait for the other operation, then run the job again.

!!! warning
    The option "Replace a lab that exists on the host" removes the containers and the lab directory of the lab of
    that name on the host, also a lab that Nautobot did not deploy. A change that you made in the running lab is lost.
    Make sure that the lab on the host is yours before you select it.

To replace the lab on the host, select the option "Replace a lab that exists on the host". The option is off by
default. With the option on, the job sends `reconfigure=true` to the host.

#### The job log of a deploy

A deploy ends with one summary line, with the node, node state, and warning counts. The job result holds only these
counts. The job writes no secret, no topology YAML, and no startup config text of its own into the job log.

The job log holds the names of the lab, the host, the nodes, and the images. For a connection error, it holds the URL
of the host. For an error of the host, it holds up to 500 characters of the containerlab error text. That text can
quote a part of the topology, a startup config included. A Golden Config text can hold device secrets.

Each user with `extras.view_jobresult` and `extras.view_joblogentry` can read the job log, also a user who cannot
view the lab. Give these permissions only to users who may read the topology of the lab.

#### Time limits

The job has a soft time limit of 1800 seconds and a hard time limit of 1900 seconds. The job makes four calls to the
host: login, image list, deploy, and inspect. With the default `request_timeout` of 300 seconds, the calls take up
to 1600 seconds:

- Login, image list, and inspect: 3 x (10 + 300) = 930 seconds.
- Deploy: 10 + 300 + 300 + 60 = 670 seconds. The connect timeout is 10 seconds. The host gives containerlab 300
  seconds, and adds a margin of 300 seconds. The job waits 60 seconds more for the response.

The rest is for the database work. If you set a larger `request_timeout`, set the soft time limit to 4 x
`request_timeout` + 600, and the hard time limit to 100 seconds more. Change the limits on the edit page of the job.
The job does not support a c9s (Kubernetes) host. The image list of a c9s host gives HTTP 500, so the job stops before
the deploy call. The containerlab default timeout for c9s is 10 minutes, so a c9s host also needs a `request_timeout` of
600 or more.

### Destroy a lab

The Destroy Lab job removes the lab of a Deployed or Failed lab from its containerlab host. It sets the Destroyed
status, and it clears the state and the container ID of each node row.

#### Turn on the job

The app turns on the job when you install the app. If an administrator turned the job off, do these steps:

1. Open Jobs > Jobs, and edit the job "Destroy Lab" in the group "Containerlab Orchestrator".
2. Select "Enabled", and save the job.

Give each user who destroys labs the permissions in the table below.

| Permission | Reason |
|---|---|
| `extras.view_job` | The user finds the job under Jobs > Jobs. |
| `extras.run_job` | The user runs the job. |
| `extras.view_jobresult` | The user opens the job result. |
| `extras.view_joblogentry` | The user reads the job log, with the warnings and the errors. |
| `containerlab_orchestrator.view_lab` | The user selects the lab, and the job checks it. |
| `containerlab_orchestrator.change_lab` | The job checks it before the destroy. |
| `containerlab_orchestrator.view_labnode` | The user sees the cleared node state on the lab page. |

The user must also be the owner of the lab, or a superuser. The job reads the host credentials from the Secrets Group
of the host, so the user needs no permission on secrets.

#### Before you use the job in production

The job has no test on a live clab-api-server yet. All its tests use a mocked host. An administrator does this check
one time for each host:

1. Deploy the lab of two `linux` nodes of the Deploy Lab check. Run Destroy Lab. Make sure that the lab is Destroyed,
   and that the two node rows have no state and no container ID.
2. Run Destroy Lab again. Make sure that the job stops with `Lab <lab> is Destroyed. Only a Deployed or Failed lab can
   destroy.`
3. Deploy the lab again, and remove it on the host with `containerlab destroy`. Run Destroy Lab. Make sure that the
   job succeeds with the warning `Host <host> has no lab named <lab>.`.

#### Who can destroy a lab

The job checks the job user in this order. The first check that fails stops the job. The lab does not change, and
the job makes no call to the host.

| Check | Message |
|---|---|
| The user can view the lab. | `You cannot destroy this lab.` The message does not name the lab. |
| The user is the owner of the lab, or a superuser. | `Only the owner of lab <lab> or a superuser can destroy it.` |
| The user has the change permission on the lab. | `You need the change permission on lab <lab> to destroy it.` |

A lab with no owner can get a destroy from a superuser only.

#### What the job removes on the host

!!! warning ""
    WARNING: This deletes the containers of the lab of this name on the host, also a lab that Nautobot did not
    deploy. Make sure that the lab on the host is yours before you run the job.

The job sends the lab name to the host. The host removes these items of the lab:

- Each container of the lab.
- The tool containers of the lab: SSHX, GoTTY, and Tailscale.
- The management network of the lab.
- The `/etc/hosts` entries and the SSH config of the lab.
- The network namespace links of the lab.
- The staged restore snapshots of the lab.
- The lab directory `clab-<lab>`, unless "Keep the lab directory" is on.

The host finds the lab by its name. So the job also removes these labs:

- A lab of that name that the server account of the host made by hand.
- A shared lab of that name.
- Each lab of that name, if the server account is a clab-api-server superuser.

Two host records with the same server URL share one set of labs. A destroy from one record removes the lab of the
other record.

The job does not remove the images or the topology file on the host. If the host has no lab of that name, or another
user of the host owns it, the job removes nothing.

#### Keep the lab directory

The lab directory holds the saved configs, the `cisco_iol` NVRAM file, the `nokia_sros` saved config, and the TLS
files of the nodes. Select "Keep the lab directory" to keep it on the host. The option is off by default. With the
option on, the job sends `cleanup=false` to the host.

Only a later Deploy Lab job with the replace option off uses the kept directory again. The replace option of Deploy
Lab removes it.

#### What a destroy changes

| Result | Lab status |
|---|---|
| The destroy call returns. | Destroyed. Each node row gets an empty state and an empty container ID. The stored inspect result gets an empty list. |
| The host has no lab of that name. | Destroyed, with a warning. |
| Another user of the host owns a lab of that name. | No change. Check the Secrets Group of the host. |
| The destroy call gives another HTTP 404. | No change. |
| The destroy call gives HTTP 500 or more, a read timeout, or a closed connection. | Failed. The lab state on the host is unknown. The stored inspect result gets `{}`. |
| The destroy call gives HTTP 409. | No change. Another operation of the lab runs. Wait for it to end, then run the job again. |
| The destroy call gives HTTP 400, 401, or 403, or the host cannot be reached. | No change. |
| A check, the login, or the soft time limit stops the job before the destroy call. | No change. |
| The soft time limit stops the destroy call. | Failed. The lab state on the host is unknown. The stored inspect result gets `{}`. |
| The soft time limit stops the job after the destroy call. | No change. The host no longer has the lab, but the job log says that the state is unknown. Run Inspect Lab to correct the status. |
| The status of the lab changes during the job. | No change. The job writes nothing. The job log tells if the host still has the lab. |
| The lab is deleted during the job. | The lab row is gone. The job log tells if the host still has the lab. |

When the status changes or the lab is deleted during the job, the job log tells the state of the host:

- `Host <host> no longer has lab <lab>.` The destroy call removed the lab, or the host had no lab of that name.
- `The lab can still run on host <host>.` The lab was deleted, and the destroy call failed with a host error.
- `Lab <lab> changed its status during the destroy, so the job did not set Failed.` The status changed, and the
  destroy call failed with a host error. The lab can still run on the host.

A container that the host cannot delete gives HTTP 500, so the lab becomes Failed. The host can also give HTTP 500
after a full destroy. Then the next Destroy Lab job finds no lab on the host, and sets Destroyed.

#### The job log of a destroy

A destroy ends with one summary line, with the count of cleared node rows and the warning count. The job result holds
only these counts. The job writes no secret, no topology YAML, and no startup config text of its own into the job
log. For an error of the host, the job log holds up to 500 characters of the error text. The deploy rules of "The job
log of a deploy" also apply.

#### Time limits

The job has a soft time limit of 1800 seconds and a hard time limit of 1900 seconds. The job makes two calls to the
host: login and destroy. With the default `request_timeout` of 300 seconds, the calls take up to 1100 seconds:

- Login: 10 + 300 = 310 seconds.
- Destroy: 10 + 300 + 300 + 120 + 60 = 790 seconds. The host gives containerlab 300 seconds, and adds a margin of 300
  seconds. The owner check of the host takes up to 120 seconds more. The job waits 60 seconds more for the response.

The Deploy Lab rule also covers Destroy Lab: set the soft time limit to 4 x `request_timeout` + 600, and the hard time
limit to 100 seconds more. A host runs one containerlab operation at a time. On a busy host, the destroy call can
wait for the other operations and give a read timeout. Then the lab becomes Failed.

### Redeploy a lab

The Redeploy Lab job removes the lab of a Deployed or Failed lab from its containerlab host, with its lab directory.
Then it deploys the stored topology YAML of the lab again. It sets the lab status, and it writes the state, the
container ID, and the management address of each node row.

#### Turn on the job

The app turns on the job when you install the app. If an administrator turned the job off, do these steps:

1. Open Jobs > Jobs, and edit the job "Redeploy Lab" in the group "Containerlab Orchestrator".
2. Select "Enabled", and save the job.

Give each user who redeploys labs the permissions in the table below.

| Permission | Reason |
|---|---|
| `extras.view_job` | The user finds the job under Jobs > Jobs. |
| `extras.run_job` | The user runs the job. |
| `extras.view_jobresult` | The user opens the job result. |
| `extras.view_joblogentry` | The user reads the job log, with the warnings and the errors. |
| `containerlab_orchestrator.view_lab` | The user selects the lab, and the job checks it. |
| `containerlab_orchestrator.change_lab` | The job checks it before the redeploy. |
| `containerlab_orchestrator.view_labnode` | The user sees the node state on the lab page. |

The user must also be the owner of the lab, or a superuser. The job reads the host credentials from the Secrets Group
of the host, so the user needs no permission on secrets.

#### Before you use the job in production

The job has no test on a live clab-api-server yet. All its tests use a mocked host. An administrator does this check
one time for each host:

1. Deploy the lab of two `linux` nodes of the Deploy Lab check. Run Redeploy Lab. Make sure that the lab is Deployed,
   and that the two node rows have new container IDs.
2. Remove the lab on the host with `containerlab destroy`. Run Redeploy Lab. Make sure that the job succeeds with the
   warning `Host <host> has no lab named <lab>.`.

#### Who can redeploy a lab

The job checks the job user in this order. The first check that fails stops the job. The lab does not change, and
the job makes no call to the host.

| Check | Message |
|---|---|
| The user can view the lab. | `You cannot redeploy this lab.` The message does not name the lab. |
| The user is the owner of the lab, or a superuser. | `Only the owner of lab <lab> or a superuser can redeploy it.` |
| The user has the change permission on the lab. | `You need the change permission on lab <lab> to redeploy it.` |

A lab with no owner can get a redeploy from a superuser only.

#### Before the redeploy

Only a Deployed or Failed lab with a stored topology YAML can redeploy. A Planned, Built, or Destroyed lab stops the
job with `Lab <lab> is <status>. Only a Deployed or Failed lab can redeploy.` For a Built or Destroyed lab, run Deploy
Lab. Labs must be able to have the Deployed, Failed, and Destroyed statuses.

Before it removes the lab, the job reads the image list of the host. If the host does not have the image of a node,
the job stops, and the lab does not change. The image rules of "Before the deploy" apply.

The job deploys the topology YAML that the lab has when the job starts. If a build writes a new topology during the
job, the job log gives a warning. Then run Redeploy Lab again.

#### What a redeploy removes

!!! warning ""
    WARNING: This deletes the containers and the lab directory of the lab of this name on the host, also a lab that
    Nautobot did not deploy. Each change in the running lab is lost. Make sure that the lab on the host is yours
    before you run the job.

The job always removes the lab directory `clab-<lab>`. So these items are lost:

- The saved configs of the nodes.
- The NVRAM file of each `cisco_iol` node.
- The saved config of each `nokia_sros` node.
- The TLS files of the nodes.

The job also removes each other item of "What the job removes on the host" of Destroy Lab: the containers, the tool
containers, the management network, the `/etc/hosts` entries, the SSH config, the network namespace links, and the
staged restore snapshots. The host finds the lab by its name. If the server account of the host is a clab-api-server
superuser, or if it made a lab of that name by hand, the job removes that lab.

#### How a redeploy runs

The job does these steps:

1. It checks the images on the host. A missing image stops the job before any change.
2. It removes the lab on the host. The destroy rules of "What a destroy changes" apply. A failure stops the job
   before the deploy.
3. It deploys the stored topology YAML. The deploy rules of "What a deploy changes" apply, from the Destroyed status.
4. It reads the node state, and it sets Deployed.

| Result | Lab status |
|---|---|
| The deploy call returns. | Deployed. Each node row gets the new state, container ID, and management address from the host. The stored inspect result gets the container list. |
| The host has no lab of that name at the destroy. | Deployed, with a warning. |
| A check, the image list call, a missing image, or the soft time limit stops the job before the destroy call. | No change. |
| The destroy call fails, or the soft time limit stops it. | As for a destroy. The job does not deploy. Run Inspect Lab to correct the status. |
| The deploy call gives HTTP 500 or more, a read timeout, a closed connection, or a response that the job cannot read. | Failed. The stored inspect result gets `{}`. |
| The deploy call gives HTTP 409, another HTTP error, or a connection error. | Destroyed. |
| The soft time limit stops the deploy call. | Failed. The lab state on the host is unknown. The stored inspect result gets `{}`. Run Inspect Lab to correct the status. |
| The inspect call fails. | Deployed. The node rows get an empty state and container ID, and the address of the build. The stored inspect result gets `{}`. The job log gives a warning. |

When the deploy call fails after the destroy, the job log adds this line:

`The job removed lab <lab> from host <host> before the deploy failed. Run Deploy Lab after you fix the cause.`

A redeploy ends with one summary line:

`Redeployed lab <lab> on host <host>: <nodes> nodes, <states> node states, <warnings> warnings.`

The job result holds only these counts. The rules of "The job log of a deploy" also apply.

#### Time limits

The job has a soft time limit of 2600 seconds and a hard time limit of 2700 seconds. The job makes five calls to the
host. With the default `request_timeout` of 300 seconds, the calls take up to 2390 seconds:

- Login, image list, and inspect: 3 x (10 + 300) = 930 seconds.
- Destroy: 790 seconds, as for Destroy Lab.
- Deploy: 670 seconds, as for Deploy Lab.

The rest is for the database work. If you set a larger `request_timeout`, set the soft time limit to 5 x
`request_timeout` + 1100, and the hard time limit to 100 seconds more. The host gets a containerlab timeout of 7200
seconds or less. Change the limits on the edit page of the job.

### Inspect a lab

The Inspect Lab job reads the containers of a lab on its containerlab host. It writes the state, the container ID,
and the management address of each node row, and it sets the lab status. The job changes nothing on the host.

Run the job when the lab page does not agree with the host. Two time limits can leave a wrong status:

- The hard time limit stops Deploy Lab after the host deployed the lab. The lab runs, but the status stays Built,
  Destroyed, or Failed.
- The soft time limit stops Destroy Lab after the host removed the lab. The status stays Deployed.

#### Turn on the job

The app turns on the job when you install the app. If an administrator turned the job off, do these steps:

1. Open Jobs > Jobs, and edit the job "Inspect Lab" in the group "Containerlab Orchestrator".
2. Select "Enabled", and save the job.

Give each user who inspects labs the permissions in the table below.

| Permission | Reason |
|---|---|
| `extras.view_job` | The user finds the job under Jobs > Jobs. |
| `extras.run_job` | The user runs the job. |
| `extras.view_jobresult` | The user opens the job result. |
| `extras.view_joblogentry` | The user reads the job log, with the warnings and the errors. |
| `containerlab_orchestrator.view_lab` | The user selects the lab, and the job checks it. |
| `containerlab_orchestrator.change_lab` | The job writes the status and the node rows. |
| `containerlab_orchestrator.view_labnode` | The user sees the node state on the lab page. |

The user does not need to be the owner of the lab. The job reads the host credentials from the Secrets Group of the
host, so the user needs no permission on secrets.

#### Before you use the job in production

The job has no test on a live clab-api-server yet. All its tests use a mocked host. An administrator does this check
one time for each host:

1. Deploy the lab of two `linux` nodes of the Deploy Lab check. Run Inspect Lab. Make sure that the lab is Deployed,
   and that each node row has the state `running` and a management address.
2. On the host, run `docker stop` on one node container. Run Inspect Lab. Make sure that the lab is Failed, and that
   the job log names the node.
3. Remove the lab on the host with `containerlab destroy`. Run Inspect Lab. Make sure that the lab is Destroyed,
   with the warning `Host <host> has no lab named <lab>.`.
4. If your labs use a tool container, such as SSHX or GoTTY, deploy a lab with one. Run Inspect Lab. Make sure that
   the job does not fail with the message of "Labs of other host users".

#### Who can inspect a lab

The job checks the job user in this order. The first check that fails stops the job. The lab does not change, and
the job makes no call to the host.

| Check | Message |
|---|---|
| The user can view the lab. | `You cannot inspect this lab.` The message does not name the lab. |
| The user has the change permission on the lab. | `You need the change permission on lab <lab> to inspect it.` |

The job does not check the owner. A user with the two permissions can inspect a lab of another owner, or a lab with
no owner.

#### Before the inspect

The job inspects only a Built, Deployed, Failed, or Destroyed lab. A Planned lab stops the job with
`Lab <lab> is Planned. The job inspects only a Built, Deployed, Failed, or Destroyed lab.` Labs must be able to have
the Deployed, Failed, and Destroyed statuses.

The job also checks the stored topology YAML, as Deploy Lab does. A lab with no topology, a topology that the job
cannot read, or a lab that changed its name after the build stops the job. Run Build Lab Topology again. In each
case, the job makes no call to the host.

#### What an inspect changes

!!! warning ""
    WARNING: The job can record a lab of this name that Nautobot did not deploy. The host user of the Secrets Group
    can make such a lab, or a second host record can have the same URL. A Built or Destroyed lab can then become
    Deployed or Failed. Make sure that the lab on the host is yours before you run Destroy Lab or Redeploy Lab.

| Result of the inspect call | Built or Destroyed lab | Deployed or Failed lab |
|---|---|---|
| Each node row has a running container. | Deployed, if the containers match the build. Else no change, with a warning. | Deployed. |
| A node row has no container, or its container does not run. | Failed, with a warning, if the containers match the build. Else no change, with a warning. | Failed, with a warning that names the nodes. |
| The host has no lab of that name. | No change, with a warning. | Destroyed, with a warning. |
| The host has only the helper containers of the lab. | Failed, with a warning. | Failed, with a warning. |
| Another user of the host owns the lab. | The job fails. No change. | The job fails. No change. |
| The host gives another error, a read timeout, or a result that the job cannot read. | The job fails. No change. | The job fails. No change. |
| The status, a field, or the build of the lab changes during the job. | The job fails. No change. | The job fails. No change. |

A node runs when the state of its container is `running`. This is a Docker and Podman state.

The containers match the build when these are true:

- Each container has the node name of a node row.
- Each node row has one container.
- The image of each container is the image of its node row. The image rules of "Before the deploy" apply.

A tool container is not a node row, so it stops a match. A Built or Destroyed lab then keeps its status, with the
warning `Host <host> runs a lab named <lab> that does not match the build of lab <lab>. The job did not change the
status.`

A helper container is a container that containerlab adds for a node, for example a Tailscale sidecar. When the host
has only these, the warning tells you to run Inspect Lab again. If the result does not change, run Destroy Lab.

When the job fails, the status, the node rows, and the stored inspect result do not change.

#### Labs of other host users

The job compares the owner of each container with the username of the Secrets Group of the host. If a container has
another owner or no owner, the job fails with this message, and the lab does not change:

`Host <host> has a lab named <lab> that another user of the host owns. The job did not read it. Check the credentials of host <host>.`

The job reads the credentials of the host from the Secrets Group of the host.

The job fails in the same way when the host user is a clab-api-server superuser, or when another user shares the lab
with the host user. In both cases, the containers have another owner. Use a host user that is not a clab-api-server
superuser.

The host reads the owner of a container from its `clab-owner` label. A tool container, such as SSHX or GoTTY,
possibly has no such label. Then each Inspect Lab job of that lab fails with this message, and changes nothing. Check
this case on your host with step 4 of the production check.

#### What the job writes

For each node row, the job finds the container whose node name is the row name. Then it writes these fields:

- The state and the container ID of the container. A row with no container gets an empty state and container ID.
- The management address that the host reports. A row with no container, or a container with no address, gets the
  address of the build. If the build has no address for the row, the row keeps its address.

The job log gives a warning in these cases:

- `Node <node> of lab <lab> has the management address <live> on host <host>, but the build gave <planned>.`
- `Host <host> has containers of lab <lab> with no node row: <names>.` A tool container, such as SSHX or GoTTY, is
  one. A container that the replace option of Deploy Lab left on the host is another.

The job also writes the stored inspect result. This is the `last_inspect` field of the lab in the REST API, at
`GET /api/plugins/containerlab-orchestrator/labs/<id>/`. The lab page does not show it. It has one of these values:

| Value | Meaning |
|---|---|
| A list of containers | The containers that the host gave to the last inspect of Inspect Lab, Deploy Lab, or Redeploy Lab. A Failed status from Inspect Lab keeps the list, so you can see which node does not run. |
| `[]` | The host had no container of the lab, the host had only helper containers, or Destroy Lab removed the lab. |
| `{}` | No result. The lab never had an inspect, an inspect call of Deploy Lab or Redeploy Lab failed, or Deploy Lab, Redeploy Lab, or Destroy Lab set Failed. |

Each user who can view the lab can read the stored inspect result. Each container in it holds the server user name
(`owner`) and the path of the topology file on the host (`labPath` and `absLabPath`). It holds no secret.

#### Inspect during another job

Do not run Inspect Lab while a Deploy Lab, Destroy Lab, or Redeploy Lab job of the lab runs. If Inspect Lab writes
first, the other job can fail with `Lab <lab> changed its status while the job ran...`. If the other job writes
first, Inspect Lab fails with `Lab <lab> changed while the job ran, so the job wrote nothing. Run the job again.`.
A build or an edit of the lab during the job gives the same failure. Then run Inspect Lab again.

The Inspect button of the lab page is disabled while a lab job of the lab runs.

Sync Labs skips a lab while another lab job of that lab runs. See "Sync all labs".

#### Rename or move a lab

Inspect Lab stops for a renamed lab, as Deploy Lab does. Run Build Lab Topology again first.

Destroy a lab before you change its host. Inspect Lab and Destroy Lab read the new host. If the new host has no lab
of that name, Inspect Lab sets Destroyed while the lab runs on the old host.

#### The job log of an inspect

An inspect ends with one summary line:

`Inspected lab <lab> on host <host>: <nodes> nodes, <running> running, <warnings> warnings. Status: <status>.`

The job result holds only the node, running, and warning counts. From the containers, the job log holds only the
container name, the node name, and the management address. It does not hold the state, the owner, the image, or the
topology paths. The rules of "The job log of a deploy" also apply.

#### Time limits

The job has a soft time limit of 700 seconds and a hard time limit of 800 seconds. The job makes two calls to the
host: login and inspect. With the default `request_timeout` of 300 seconds, the calls take up to 2 x (10 + 300) = 620
seconds. The rest is for the database work.

If you set a larger `request_timeout`, set the soft time limit to 2 x `request_timeout` + 100, and the hard time
limit to 100 seconds more. Change the limits on the edit page of the job.

If the login token ends during the inspect call, the job logs in again and sends the call again. Then the job makes
four calls, up to 1240 seconds, and the soft time limit can stop it. The job then fails with
`Lab <lab>: the job time limit stopped the inspect. The lab did not change.` Run the job again.

### Sync all labs

The Sync Labs job inspects each lab in scope, with the rules of Inspect Lab. Schedule it, and each lab page then
shows the current node state and status. The job changes nothing on the host. After the production check of Inspect
Lab, run Sync Labs one time by hand, and make sure that each lab in scope has a result line.

#### Turn on the job

The app turns on "Sync Labs" when you install the app. If an administrator turned the job off, do the steps of "Turn on the job" of Inspect Lab. Give the user of the schedule these permissions:

| Permission | Reason |
|---|---|
| `extras.view_job` | The user finds the job under Jobs > Jobs. |
| `extras.run_job` | The user runs the job, and makes a schedule of it. |
| `extras.view_scheduledjob` | The user sees the schedule under Jobs > Scheduled Jobs. |
| `extras.view_jobresult` | The user opens the job result. |
| `extras.view_joblogentry` | The user reads the job log, with the warnings and the errors. |
| `containerlab_orchestrator.view_lab` | The job reads only the labs that the user can view. |
| `containerlab_orchestrator.change_lab` | The job writes only the labs that the user can change. |
| `containerlab_orchestrator.view_labnode` | The user sees the node state on the lab page. |

#### Schedule the job

1. Open Jobs > Jobs > Sync Labs, and click Run.
2. Select "Recurring daily", or "Recurring custom" with a crontab such as `0 */2 * * *`.
3. Make the interval longer than the hard time limit of the job.

The job runs as the user who makes the schedule. If your site has an approval workflow, the schedule waits for
approval. The job is a singleton. A second run that starts while a run continues ends Failed with
`Job 'Sync Labs' is a singleton and already running.`, and changes nothing. Do not select "Ignore singleton lock".

If somebody deletes the user of the schedule, Nautobot turns off the schedule and sets its state to Errored. Nautobot
3.2.9 also writes one Failed result with the text "Use 'Assume Ownership' on the scheduled job detail view to reassign
it.". Use "Assume Ownership" on the scheduled job, then turn on the schedule again. Nautobot 3.1 writes no result and
has no "Assume Ownership". Delete the schedule, and make it again as another user.

#### Which labs the job reads

The job reads each Deployed or Failed lab that the user can view and change, in the order of the host name, then the
lab name. It reads the list one time, when it starts. Other labs get no log line and no call. A lab that the job sets
to Destroyed leaves the scope. Run Inspect Lab for a Built or Destroyed lab.

For each host, the job logs in one time, reads each lab, then writes each lab that it read. When the job reads 2 or
more labs of a host, and the host reports no lab for each one, the job changes none of them. Each lab then gets
`Lab <lab> on host <host>: the host reported no lab for each of its <count> labs, so the job did not change them.
Check the host, then run Inspect Lab.` The count is only the labs that the job read, not the skipped or failed labs.
When the job reads one lab only, it sets that lab to Destroyed. Destroy a lab before you change its host.

#### What a sync changes

The "Deployed or Failed lab" column of the table in "What an inspect changes" applies. The job does not save a lab
with no change. A change in the order of the containers or in the uptime text of a container is no change. A lab
with no change gets no change log entry, its last update time stays the same, and `last_inspect` keeps the older
uptime text. Inspect Lab saves the lab on each run.

#### Labs with a lab job that runs

Just before it reads a lab, the job checks for a Build Lab Topology, Deploy Lab, Redeploy Lab, Destroy Lab, or Inspect
Lab job of that lab that is not done. If Nautobot queued that job in the last 6 hours, Sync Labs skips the lab with
the warning `Lab <lab> on host <host> has a lab job that runs, so the job did not sync the lab. Run Inspect Lab after
that job ends.` A skip alone does not make the run Failed. Keep the hard time limit of each lab job less than 6 hours.
A lab job can still start after the check. Then one of the two jobs fails, as "Inspect during another job" shows.

#### Hosts that fail

A login error fails each lab of that host. When a call to a host gets no response, each later lab of that host gets
`Lab <lab> on host <host>: the host gave no response to an earlier call of this job, so the job did not sync the
lab.` An unexpected error, such as a database lock timeout, gives `Lab <lab> on host <host>: the job got an unexpected
error (<error type>). The job continued with the next lab.` The other hosts continue, and the run ends Failed.

#### The job log of a sync

The job logs one result line for each lab in scope. A lab that synced gets its inspect warnings, then one of these:

- `Synced lab <lab> on host <host>: <nodes> nodes, <running> running, <warnings> warnings. Status: <status>.`
- `Lab <lab> on host <host> did not change: <nodes> nodes, <running> running, <warnings> warnings. Status: <status>.`

A lab with an error gets `Lab <lab> on host <host>: <error>`. The job ends with
`Sync Labs read <labs> labs: <changed> changed, <unchanged> did not change, <skipped> skipped, <failed> failed.` The
job result holds only these counts. The rules of "The job log of an inspect" also apply.

To see the last sync of a lab, open Jobs > Job Results, and filter by the job "Sync Labs". The lab page does not.

#### Time limits

The job has a soft time limit of 3500 seconds and a hard time limit of 3600 seconds. The job makes one login for each
host, and one inspect for each lab. A 401 adds one login and one retry. So the worst case is (labs + hosts) x (10 +
`request_timeout`) seconds, plus 2 calls for each 401. With the default `request_timeout` of 300 seconds, 3500 covers
10 slow calls. A host that gives no response uses about one wait, because the job skips its other labs.

Set the soft time limit to the worst case + 100, and the hard time limit to 100 seconds more. Change the limits on
the edit page of the job. If the soft time limit stops the job, each lab with no result line gets `Lab <lab> on host
<host>: the job time limit stopped the job before it logged a result for this lab. Run Inspect Lab to check the lab.`

### Check a lab against intent

The Check Lab Against Intent job compares a Deployed lab with the data in Nautobot. It writes a report to the lab.
The main tab of the lab page shows the last report in the "Last check" panel. A lab with no report shows "This lab
has no check. Run Check Lab Against Intent." [AI Tools](ai_tools.md#check-a-lab-against-intent) tells how to set up
the job and gives the rule table. The check supports the kinds `ceos`, `nokia_srlinux`, and `srl`.

#### The Last check panel

The top of the panel shows:

- A badge with the result of the lab.
- The time of the check and the name of the agent.
- A "Job Result" link to the job result of the check.
- The count of the rows for each row result, for example `12 passed, 1 failed, 4 skipped, 0 errors.`

| Lab result | Meaning |
|---|---|
| `pass` | No row failed, no row is an error, and the job checked one node or more. |
| `fail` | One row or more failed. |
| `incomplete` | No row failed. The job checked no node, or one row or more is an error. |

The table of the panel has one row for each check:

| Column | What it shows |
|---|---|
| Node | The node name in the lab. |
| Check | `lldp`, `interface`, `bgp`, or `ospf`. |
| Subject | The interface, the peer, or the neighbor of the check. |
| Result | `pass`, `fail`, `skipped`, or `error`. |
| Reason | Why the row has this result. |
| Explanation | The text of the agent for a `fail` or `error` row. It is empty when the agent gave no text. |
| Command | The show command that the job ran. |
| Return code | The return code of the command. |

A node that the job cannot check gets one `skipped` row, with one of these reasons:

| Reason | Cause |
|---|---|
| `Node <node> has kind <kind>, which has no allowed show commands.` | The node is a stub node, or its kind has no allowed show commands. |
| `Node <node> has no device in Nautobot.` | The device of the node was deleted. |
| `You cannot view the device of node <node>.` | The user of the job cannot view the device of the node. The job runs no show command on it. |
| `Node <node> does not run on the host.` | The container of the node does not run now. |

The panel shows all stored text as plain text. The labs REST API returns the report in the read-only field
`last_check`, also in the list of labs. The report can be large in a lab with many nodes.

#### When the report is cleared

A report shows the lab as it was at the time of the check. These jobs clear the report:

- Deploy Lab and Redeploy Lab, when they succeed and when they fail.
- Destroy Lab, when it succeeds and when it fails.
- Inspect Lab and Sync Labs, when they set a status other than Deployed.

Inspect Lab, Sync Labs, and Build Lab Topology keep the report when the lab stays Deployed. An edit of the lab does
not change the report.

### Startup configs

The topology builder can give each lab node a startup config from Nautobot data. The topology builder makes the
config. The Build Lab Topology job writes it into the stored topology YAML. Stub nodes get no startup config.

#### Config source

The builder finds the config source of each node in this order:

1. The config source of the node mapping of the device, if it is set.
2. The default config source of the lab.
3. None, if the lab has no default config source.

A device with no node mapping uses the default mapping, which has no config source. So the lab default applies.

| Config source | Result |
|---|---|
| None (kind default) | The node gets no startup config. containerlab uses the default config of the kind. |
| Jinja2 template | The builder renders the config template of the node mapping. |
| Golden Config intended, Golden Config backup | The builder reads the intended or the backup config of the device from Golden Config, then renames the interfaces. |

The build continues when a node gets no config because of a problem. The build gives one warning for the node. A
missing template, a template error, and an empty output each give a warning.

#### Jinja2 template

The template gets these variables:

- `device`: the Nautobot device of the node.
- `lab`: the lab.
- `interface_map`: a dict of each physical interface name to its container interface name. It holds each row of the
  interface table of the node mapping. It also holds the name that the builder gave to each linked interface, for
  example a fallback `eth3`.

The render does not HTML-escape a value. So `a&b<c>` stays `a&b<c>`.

!!! warning
    A template can read Nautobot data. Each user who can view the lab can see the result. Give the change permission
    on node mappings only to users that you trust.

#### Golden Config

The Golden Config sources need the `golden-config` extra and the apps `nautobot_plugin_nornir` and
`nautobot_golden_config` in `PLUGINS` (see the install guide). If Golden Config is not installed, a node with a
Golden Config source gets a warning and no startup config.

If Golden Config is not installed, the node mapping and lab forms do not show the Golden Config sources, and the
REST API rejects a new Golden Config source. A record that already has a Golden Config source keeps it:

- The edit form shows the source as "Golden Config intended (Golden Config not installed)" or "Golden Config backup
  (Golden Config not installed)". A save does not change it.
- A save of another field passes in the forms, in a bulk edit, and in the REST API.
- To stop the warning, select another source.

The builder reads the Golden Config record of the device with the permissions of the build user. These cases give a
warning and no startup config:

- The device has no Golden Config record, or the build user cannot view the record.
- The intended or the backup config of the record is empty, or has only spaces.

#### Interface rename

A Golden Config text uses the physical interface names of the device. The builder changes each name that has a row in
the interface table of the node mapping to the `container_name` of the row. These are the rules:

- The builder uses the rows of the interface table only. A linked interface with no row gets a warning, and its name
  in the text does not change.
- A name changes only as a whole word. `GigabitEthernet0/0/1` does not change in `GigabitEthernet0/0/10`,
  `TenGigabitEthernet0/0/1`, or `GigabitEthernet0/0/1/2`.
- A subinterface keeps its number. `Gi0/0/1.100` becomes `<container_name>.100`.
- The builder also changes the short form of each name. The short forms are `Gi` (`GigabitEthernet`), `Te`
  (`TenGigabitEthernet`, `TenGigE`), `Fa` (`FastEthernet`), `Et` (`Ethernet`), `Hu` (`HundredGigabitEthernet`,
  `HundredGigE`), and `Po` (`Port-channel`).
- If two names give the same short form, for example `TenGigabitEthernet0/1` and `TenGigE0/1`, the builder does not
  change that short form. If a short form is also a name in the table, the row of that name applies.
- The longest name matches first. The builder changes all names in one pass, so a new name does not change again.
- The match is case-sensitive. `gigabitethernet0/0/1` does not change.
- The rename does not change an interface range correctly. In `Gi0/1-Gi0/4`, only the first name changes, so the
  text becomes `eth1-Gi0/4`. Write each interface on its own line in the Golden Config text.

The node OS must accept the new name. containerlab v0.56.0 and later accept the interface alias of the kind as a
link name, for example `Ethernet0/1` for `cisco_iol`. Put that alias in the `container_name` column, so the config
gets a name that the node OS uses. Some kinds, for example `ceos`, have no alias. See the [examples](#examples).

A kind with no alias can use the physical names in its config. In a `ceos` node, the link `eth49` is the interface
`Ethernet49`. For such a kind, clear "Rename interfaces" on the node mapping. The builder then uses the Golden Config
text as it is, and it gives no rename warning. The interface table still gives the link names.

With "Rename interfaces" cleared, give each container name the same port number as its physical name. For example,
map `Ethernet49` to `eth49`. The builder does not compare the two numbers. If `Ethernet1` maps to `eth3`, the config
sets up `Ethernet1`, but the link connects to `Ethernet3`.

A device with no node mapping gets the default mapping, which always renames. To keep the physical names for such a
device, add a node mapping for its Device Type or its Platform.

The Jinja2 source does not rename. A template uses `interface_map` directly.

#### What the stored YAML shows

containerlab changes the text of a startup config before the node gets it. It replaces a `$` variable with a value
from the host environment, and it runs a `{{` action as a Go template. Some kinds do this two times. So the builder
escapes each `$` and `{{` for the kind of the node, and the node gets the text unchanged. Each `$` becomes `$$` or
more, and each `{{` becomes ``{{`{{`}}`` or more. Do not edit the escaped text by hand.

| Kinds | `$` in the stored YAML | Template layers of `{{` |
|---|---|---|
| `cisco_vios`, `arrcus_arcos`, `6wind_vsr` | `$$` | 1 |
| `cisco_iol` | `$$` | 2 |
| `nokia_srlinux` and `srl` with a CLI config, and each other kind that reads a startup config | `$$$$` | 2 |
| `nokia_srlinux` and `srl` with a JSON config, `nokia_srsim` | `$$$$$$$$` | 3 |

Some kinds, for example `linux` and `sonic-vs`, do not read a startup config. The node of such a kind does not get
the text.

The builder adds a final newline to each config. So containerlab always reads the text as a config, and never as a
path on the host or a URL.

containerlab also replaces `__clabNodeName__`, `__clabDir__`, `__clabNodeDir__`, and `__clabLabName__` in the text.
The builder does not escape these names.

#### Full and partial configs

For most kinds, the startup config replaces the default config of the kind. The kinds `cisco_iol`, `cisco_vios`,
`nokia_srsim`, `nokia_sros`, `ciena_saos`, and `6wind_vsr` read the text as a partial config. `nokia_srlinux` and
`srl` also read a CLI config as a partial config. containerlab adds a partial config
to the default config of the kind.

#### Redeploy

The builder writes `enforce-startup-config: true` on each node with a startup config. So a deploy of a new build
writes the new config, and a redeploy removes a change that you make in the running lab.

Redeploy Lab and the option "Replace a lab that exists on the host" of Deploy Lab remove the lab directory. So a
`cisco_iol` node gets a new NVRAM file, and a `nokia_sros` node gets the new partial config.

There are two exceptions. They apply only to a Deploy Lab job with the replace option off, after a Destroy Lab job
with "Keep the lab directory" on:

- A `cisco_iol` node keeps its NVRAM file when it exists, so it boots with its saved config.
- A `nokia_sros` node applies the partial config only when the lab directory has no saved config.

#### Who can see a startup config

The startup config text is in the topology YAML of the lab. A Golden Config text can hold secrets of the device.
The app leaves the topology YAML out of the change log, the webhook payloads, the job hook payloads, and the labs
REST API. Each user who can view the lab can see it on the Topology YAML tab, in the topology download, GraphQL,
export templates, and custom links. containerlab also
writes a copy of the text to the disk of the containerlab host.

#### Who can read the job log

The job log of a build holds no topology YAML and no startup config text, with one exception. A warning for a
config template that did not render holds the error text of the template. Each user with the view permission on job
results and job log entries can read the job log.

## Screenshots

The screenshots show the lab of [Getting Started](app_getting_started.md) on Nautobot 3.2.9, with one more device
outside the lab. That device gives the stub node `stub-edge1`.

The labs list, under **Containerlab > Labs**:

![The labs list with the lab nbdocs-demo, Deployed](../images/labs-list.png)

The main tab of a Deployed lab, with the job buttons, the Devices panel, and the Nodes table:

![The lab page of nbdocs-demo, with each node running](../images/lab-deployed.png)

The "Topology" tab after Inspect Lab:

![The topology graph, with each node green and the stub node as a square](../images/lab-topology.png)

The "Topology YAML" tab:

![The topology YAML of nbdocs-demo, with the Download YAML button](../images/lab-topology-yaml.png)

A node mapping for a Platform, with its interface table:

![The node mapping of the platform Nokia SR Linux, with two interface rows](../images/node-mapping.png)

A containerlab host:

![The containerlab host local-clab, with Verify SSL off and its Secrets Group](../images/containerlab-host.png)
