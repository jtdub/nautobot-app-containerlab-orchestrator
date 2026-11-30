# Uninstall the App from Nautobot

Here you will find any steps necessary to cleanly remove the App from your Nautobot environment.

## Destroy the labs

The lab containers stay on the hosts when you remove the app. Run the
[Destroy Lab](../user/app_use_cases.md#destroy-a-lab) job for each lab that has containers on a host.

## Delete the AI Tool records

Do this step only if you use nautobot-ai-models with the app. The Job records of the app stay in the database
after you remove the app, and an AI Tool record of kind "Nautobot Job" protects its Job from a delete.

1. Set `enable_ai_integration` to `False` in the `containerlab_orchestrator` entry of `PLUGINS_CONFIG`.
2. Restart Nautobot, the workers, and the scheduler. Else the next migrate writes the Job records again.
3. Remove each AI Agent Tool binding to a `clab_*` record. A binding also protects its AI Tool record.
4. Open the **AI Tools** list page, and delete each `clab_*` record.

Then you can delete the Jobs of the app.

## Database Cleanup

Before you remove the app from `nautobot_config.py`, roll back the migrations of the app.

!!! warning ""
    WARNING: This command deletes all the data of the app: the hosts, the node mappings, the interface mappings, the
    labs, and the lab nodes. You cannot undo it. Make a backup of the database before you run the command.

```shell
nautobot-server migrate containerlab_orchestrator zero
```

The Secrets and the Secrets Groups of the hosts are Nautobot objects, so they stay. Delete them if you do not need
them.

## Remove App configuration

Remove the configuration you added in `nautobot_config.py` from `PLUGINS` & `PLUGINS_CONFIG`.

## Uninstall the package

```shell
pip uninstall nautobot-containerlab-orchestrator
```

Remove `nautobot-containerlab-orchestrator` from `local_requirements.txt`. Then restart the Nautobot, worker, and scheduler
services.

```shell
sudo systemctl restart nautobot nautobot-worker nautobot-scheduler
```
